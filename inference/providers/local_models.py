"""Models served by a program on this computer: llama.cpp's llama-server, Ollama or LM Studio.

All three speak the OpenAI chat format under ``/v1``, which north already speaks, so
the calls themselves are :class:`OpenAICompatibleProvider`'s. What ``/v1/models``
does not say is the context the server loaded each model with and whether the model
can call tools. Each server says that at its own address, so one small reader per
server asks for it.

The context matters most. A local server accepts only the context it was started
with, often far below what the model supports, and a longer prompt fails or is cut
without an error. So the provider declares it as the endpoint's limit
(:attr:`ModelInfo.context_limit`), which routing and compaction respect.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Protocol
from urllib.parse import urlsplit, urlunsplit

import httpx

from inference.capability import ModelCapability, ModelInfo, quality_from_cost
from inference.constants import LOCAL_WAIT_SECONDS, OLLAMA_DEFAULT_CONTEXT
from inference.exceptions import PoolRefreshError
from inference.models import CompletionRequest, CompletionResponse, ToolCallRequest, ToolCallResponse
from inference.providers.openai_compat import OpenAICompatibleProvider

logger = logging.getLogger(__name__)

PROVIDER_NAME = "local_models"
# Only a server on this computer: north never sends a prompt to another host as "local".
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_READ_TIMEOUT_SECONDS = 10.0


class LocalServerAddressError(ValueError):
    """The address is not a server on this computer."""


def server_root(address: str) -> str:
    """*address* as the server's root URL, without a trailing ``/v1``.

    Raises :class:`LocalServerAddressError` unless it names this computer, so a
    typing mistake can never send prompts to another host.
    """
    parts = urlsplit(address.strip())
    if parts.scheme not in ("http", "https") or (parts.hostname or "") not in _LOOPBACK_HOSTS:
        raise LocalServerAddressError(
            f"{address!r} is not a server on this computer. Use an address such as http://localhost:8080."
        )
    path = parts.path.rstrip("/").removesuffix("/v1")
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


@dataclass(frozen=True)
class ServedModel:
    """What a server says about one model it serves. None means it did not say."""

    context: int | None = None
    tools: bool | None = None
    vision: bool | None = None
    reasoning: bool | None = None
    chat: bool = True
    # True when *context* is the server's documented default, not what it said for this model.
    context_assumed: bool = False


class _ServerReader(Protocol):
    """Asks one kind of server about its models; None when this is not that kind of server."""

    async def read(self, client: httpx.AsyncClient, listing: list[dict]) -> dict[str, ServedModel] | None: ...


async def _get_json(client: httpx.AsyncClient, method: str, path: str, **kwargs) -> dict | None:
    """The JSON reply, or None when the server does not answer this address with JSON."""
    try:
        response = await client.request(method, path, **kwargs)
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


class _LlamaServerReader:
    """llama.cpp's llama-server: ``meta.n_ctx`` in /v1/models, tool support in /props."""

    async def read(self, client: httpx.AsyncClient, listing: list[dict]) -> dict[str, ServedModel] | None:
        if not any(isinstance(entry.get("meta"), dict) and "n_ctx" in entry["meta"] for entry in listing):
            return None
        served: dict[str, ServedModel] = {}
        for entry in listing:
            model_id = entry.get("id")
            if not isinstance(model_id, str):
                continue
            # A server with several models (router mode) answers /props for the one named.
            props = await _get_json(client, "GET", "/props", params={"model": model_id}) or {}
            caps = props.get("chat_template_caps") or {}
            modalities = props.get("modalities") or {}
            served[model_id] = ServedModel(
                context=_positive_int((entry.get("meta") or {}).get("n_ctx")),
                tools=caps.get("supports_tools") if isinstance(caps.get("supports_tools"), bool) else None,
                vision=modalities.get("vision") if isinstance(modalities.get("vision"), bool) else None,
            )
        return served


class _LMStudioReader:
    """LM Studio: one list at /api/v1/models with the loaded context and the capabilities."""

    async def read(self, client: httpx.AsyncClient, listing: list[dict]) -> dict[str, ServedModel] | None:
        del listing
        payload = await _get_json(client, "GET", "/api/v1/models")
        models = payload.get("models") if payload else None
        if not isinstance(models, list):
            return None
        served: dict[str, ServedModel] = {}
        for entry in models:
            if not isinstance(entry, dict) or not isinstance(entry.get("key"), str):
                continue
            loaded = entry.get("loaded_instances") or []
            config = (loaded[0].get("config") or {}) if loaded and isinstance(loaded[0], dict) else {}
            caps = entry.get("capabilities") or {}
            served[entry["key"]] = ServedModel(
                # Not loaded yet: LM Studio loads it with a context nobody can read in advance.
                context=_positive_int(config.get("context_length")),
                tools=caps.get("trained_for_tool_use") if isinstance(caps.get("trained_for_tool_use"), bool) else None,
                vision=caps.get("vision") if isinstance(caps.get("vision"), bool) else None,
                reasoning=bool(caps.get("reasoning")) if "reasoning" in caps else None,
                chat=entry.get("type") == "llm",
            )
        return served


class _OllamaReader:
    """Ollama: capabilities in /api/show, the loaded context in /api/ps."""

    async def read(self, client: httpx.AsyncClient, listing: list[dict]) -> dict[str, ServedModel] | None:
        running = await _get_json(client, "GET", "/api/ps")
        if running is None:
            return None
        loaded = {
            entry.get("model") or entry.get("name"): _positive_int(entry.get("context_length"))
            for entry in running.get("models") or []
            if isinstance(entry, dict)
        }
        served: dict[str, ServedModel] = {}
        for entry in listing:
            model_id = entry.get("id")
            if not isinstance(model_id, str):
                continue
            details = await _get_json(client, "POST", "/api/show", json={"model": model_id}) or {}
            capabilities = details.get("capabilities")
            caps = set(capabilities) if isinstance(capabilities, list) else None
            # Ollama says the context only for a loaded model, or one saved with num_ctx.
            # OLLAMA_CONTEXT_LENGTH appears in no reply, so until then its default stands.
            context = loaded.get(model_id) or _num_ctx(details.get("parameters"))
            served[model_id] = ServedModel(
                context=context or OLLAMA_DEFAULT_CONTEXT,
                tools=("tools" in caps) if caps is not None else None,
                vision=("vision" in caps) if caps is not None else None,
                reasoning=("thinking" in caps) if caps is not None else None,
                chat=caps is None or "completion" in caps,
                context_assumed=context is None,
            )
        return served


# llama-server is recognised from /v1/models itself, so it is asked first and costs no extra call.
_READERS: tuple[_ServerReader, ...] = (_LlamaServerReader(), _LMStudioReader(), _OllamaReader())


def _positive_int(value: object) -> int | None:
    return value if isinstance(value, int) and value > 0 else None


def _num_ctx(parameters: object) -> int | None:
    """``num_ctx`` from Ollama's parameters, which arrive as lines of "name value"."""
    if not isinstance(parameters, str):
        return None
    for line in parameters.splitlines():
        name, _, value = line.strip().partition(" ")
        if name == "num_ctx" and value.strip().isdigit():
            return int(value.strip())
    return None


def _model_info(model_id: str, served: ServedModel) -> ModelInfo:
    caps: set[ModelCapability] = set()
    if served.chat:
        caps.add(ModelCapability.COMPLETION)
        # Unknown is not exclusion: a model the server says nothing about may still call tools.
        if served.tools is not False:
            caps.add(ModelCapability.TOOL_CALLS)
        if served.vision:
            caps.add(ModelCapability.VISION)
        if served.reasoning:
            caps.add(ModelCapability.REASONING)
    return ModelInfo(
        model_id=model_id,
        provider_name=PROVIDER_NAME,
        capabilities=frozenset(caps),
        context_window=served.context or 0,
        cost_per_token=0.0,
        base_quality=quality_from_cost(0.0),
        context_limit=served.context,
    )


class LocalModelsProvider(OpenAICompatibleProvider):
    """Chat completions and tool calls from a model server on this computer.

    Calls run one at a time: a laptop has memory for one model's work at once, and
    a second request either waits in the server's queue or doubles its memory.
    """

    def __init__(self, address: str) -> None:
        root = server_root(address)
        super().__init__(name=PROVIDER_NAME, base_url=f"{root}/v1", wait_seconds=LOCAL_WAIT_SECONDS)
        self._root = root
        # The server's own addresses (/props, /api/show) are outside /v1.
        self._server = httpx.AsyncClient(base_url=root, timeout=_READ_TIMEOUT_SECONDS)
        self._models: dict[str, ModelInfo] = {}
        self._learned_context: dict[str, int] = {}
        self._one_at_a_time = asyncio.Semaphore(1)

    def get_models(self) -> dict[str, ModelInfo]:
        return dict(self._models)

    async def refresh(self) -> None:
        """List the server's models, with the context and abilities it reports for each."""
        try:
            response = await self._client.get("/models", timeout=_READ_TIMEOUT_SECONDS)
            response.raise_for_status()
            listing = response.json().get("data") or []
        except httpx.HTTPError as e:
            raise PoolRefreshError(f"The model server at {self._root} did not answer: {e}") from e
        except (ValueError, AttributeError) as e:
            raise PoolRefreshError(f"The model server at {self._root} did not list its models") from e
        listing = [entry for entry in listing if isinstance(entry, dict)]
        served = await self._describe(listing)
        self._models = {
            entry["id"]: _model_info(entry["id"], self._with_learned_context(entry["id"], served.get(entry["id"])))
            for entry in listing
            if isinstance(entry.get("id"), str)
        }
        unknown = sorted(model_id for model_id, info in self._models.items() if not info.context_limit)
        if unknown:
            logger.warning("The model server at %s does not say the context of %s", self._root, ", ".join(unknown))

    def _with_learned_context(self, model_id: str, served: ServedModel | None) -> ServedModel:
        """*served*, with the context the server last said for this model in place of an assumed one.

        Ollama says a model's context only while the model is loaded, and unloads it after five idle
        minutes. Without this, the model would fall back to the small default at the next refresh.
        """
        served = served or ServedModel()
        if served.context and not served.context_assumed:
            self._learned_context[model_id] = served.context
            return served
        learned = self._learned_context.get(model_id)
        return replace(served, context=learned, context_assumed=False) if learned else served

    async def _describe(self, listing: list[dict]) -> dict[str, ServedModel]:
        for reader in _READERS:
            served = await reader.read(self._server, listing)
            if served is not None:
                return served
        return {}

    async def aclose(self) -> None:
        await self._server.aclose()
        await super().aclose()

    def _request_body_fields(self, request: CompletionRequest | ToolCallRequest) -> dict:
        # Tool calls stream; a local server sends the token counts only when asked.
        return {"stream_options": {"include_usage": True}} if isinstance(request, ToolCallRequest) else {}

    async def complete(self, model_id: str, request: CompletionRequest) -> CompletionResponse:
        async with self._one_at_a_time:
            return await super().complete(model_id, request)

    async def complete_with_tools(
        self,
        model_id: str,
        request: ToolCallRequest,
        token_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> ToolCallResponse:
        async with self._one_at_a_time:
            return await super().complete_with_tools(model_id, request, token_callback)
