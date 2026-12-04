"""Anthropic (Claude) inference provider.

Not OpenAI-compatible - Claude's Messages API has its own shape (a top-level
`system` field, typed content blocks, no `choices[0].message`), so this does
not subclass `OpenAICompatibleProvider` the way Gemini/Groq/OpenCode Zen do.
It talks to Claude through the official `anthropic` SDK rather than hand-rolled
HTTP, per the project's own guidance for building on the Claude API.

`ToolCallRequest.messages`/`.tools` arrive in OpenAI's wire format - that is
what every agent in this codebase builds and what `context_compaction.py`
mutates in place - so this module's job is translating between that shape and
Anthropic's on every call, in both directions. See `_to_anthropic_messages`
and `_to_anthropic_tools` for the request side, `_tool_call_response` for the
response side.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import anthropic

from inference.capability import ModelCapability, ModelInfo, quality_from_cost
from inference.exceptions import (
    InferenceError,
    ModelDegenerateError,
    ModelNotFoundError,
    ModelRateLimitedError,
    ModelRefusedError,
    PaymentRequiredError,
    PoolRefreshError,
    ProviderAuthError,
    ProviderUnavailableError,
    TranscriptionError,
    error_for_status,
)
from inference.models import (
    CompletionRequest,
    CompletionResponse,
    EmbedRequest,
    EmbedResponse,
    ToolCall,
    ToolCallRequest,
    ToolCallResponse,
    TranscriptionRequest,
    TranscriptionResponse,
)
from inference.transcript import message_text, system_notes_in_place

logger = logging.getLogger(__name__)

# Non-streaming complete() calls are typically short (classification, judgement
# checks); streaming complete_with_tools() calls are the agent loop and can run
# long. Different defaults for the same reason north's own SDK guidance gives:
# a low non-streaming default stays well clear of the SDK's ~10-minute
# non-streaming timeout guard, a high streaming one doesn't cut off real work.
_DEFAULT_MAX_TOKENS_COMPLETE = 16_000
_DEFAULT_MAX_TOKENS_TOOLS = 64_000

# A 5-minute cache entry: an agent's steps start well within 5 minutes of each
# other, and each read renews it. Writing costs 1.25x input, reading 0.1x or less.
_CACHED: dict[str, str] = {"type": "ephemeral"}
# A 1-hour entry for the tools and system prompt, which every task shares. Chat
# turns come 5 to 60 minutes apart as often as under 5 (28 and 57 of the first
# calls, 2026-11-12 to 11-22), and each of those wrote the whole prefix again.
# Writing costs 2x input. A longer entry must come before a shorter one, so the
# conversation's 5-minute marker stays after it.
_CACHED_LONG: dict[str, str] = {"type": "ephemeral", "ttl": "1h"}
# The kinds of block that can hold a cache marker. A thinking block and an empty text block cannot.
_HOLDS_CACHE_MARKER = frozenset({"text", "image", "document", "tool_use", "tool_result"})

# Asked for on every agent step of a model that takes it. Without `display`, current
# models return thinking blocks with empty text, and there is nothing to show.
_THINKING: dict[str, str] = {"type": "adaptive", "display": "summarized"}

# Claude's turns kept so its thinking can go back with them. A few KB each; the
# oldest are dropped first, and a dropped one only costs that thinking.
_MAX_KEPT_TURNS = 512
# How the API says a thinking block no longer matches the conversation around it.
_BOUND_ELSEWHERE = "bound to a different conversation"

# Anthropic does not publish price via the Models API, so context window comes
# from client.models.list() live, but price is this table - it is the one
# thing about a Claude model this provider cannot discover at runtime.
#
# Each token class has its own rate. The table had one rate per model, the
# output rate, and charged input with it, and it predated the 5.5 models,
# which fell to a $10/M guess: Haiku 5.5 input was charged 100 times over, and
# north recorded $192.51 for calls that cost $12.86. A model missing from the
# table is unpriced, not guessed at: its calls record no cost.
# Source: Anthropic's pricing (claude-api skill reference), checked 2026-11-10.


@dataclass(frozen=True)
class _Rates:
    """USD per million tokens."""

    input: float
    output: float
    cache_read: float

    @property
    def cache_write(self) -> float:
        """A 5-minute cache entry costs 1.25x input."""
        return self.input * 1.25

    @property
    def cache_write_long(self) -> float:
        """A 1-hour cache entry costs 2x input."""
        return self.input * 2


_PRICES: dict[str, _Rates] = {
    "claude-fable-5-2": _Rates(8.00, 40.00, 0.20),
    "claude-mythos-5-2": _Rates(8.00, 40.00, 0.20),
    "claude-fable-5-1": _Rates(10.00, 50.00, 0.25),
    "claude-mythos-5-1": _Rates(10.00, 50.00, 0.25),
    "claude-fable-5": _Rates(10.00, 50.00, 1.00),
    "claude-mythos-5": _Rates(10.00, 50.00, 1.00),
    "claude-opus-5-5": _Rates(4.00, 20.00, 0.20),
    "claude-opus-5": _Rates(5.00, 25.00, 0.50),
    "claude-opus-4-8": _Rates(5.00, 25.00, 0.50),
    "claude-opus-4-7": _Rates(5.00, 25.00, 0.50),
    "claude-opus-4-6": _Rates(5.00, 25.00, 0.50),
    "claude-sonnet-5-5": _Rates(2.00, 10.00, 0.10),
    "claude-sonnet-5": _Rates(2.00, 10.00, 0.20),
    "claude-sonnet-4-6": _Rates(3.00, 15.00, 0.30),
    "claude-haiku-5-5": _Rates(0.10, 0.50, 0.01),
    "claude-haiku-4-5": _Rates(1.00, 5.00, 0.10),
    # What models.list() returns for Haiku 4.5.
    "claude-haiku-4-5-20251001": _Rates(1.00, 5.00, 0.10),
}
# Above this many prompt tokens a call is billed at the long-prompt rates.
_LONG_PROMPT_PRICES: dict[str, tuple[int, _Rates]] = {
    "claude-haiku-5-5": (100_000, _Rates(0.50, 2.50, 0.05)),
}
# Routing still needs a figure to rank a model it cannot price; price_known=False
# says it is an estimate, and no call is ever charged at it.
_ROUTING_ESTIMATE_PER_OUTPUT_TOKEN = 10.00e-6


def _model_price(model_id: str) -> tuple[float, bool]:
    """(USD per output token, price_known) for ranking a live model."""
    rates = _PRICES.get(model_id)
    if rates is None:
        return _ROUTING_ESTIMATE_PER_OUTPUT_TOKEN, False
    return rates.output / 1_000_000, True


# ---------------------------------------------------------------------- #
# Request translation: OpenAI wire format (what every caller in this
# codebase builds) -> Anthropic Messages API shape.
# ---------------------------------------------------------------------- #


def _to_anthropic_user_content(content: Any) -> str | list[dict]:
    """A user turn's content, translating OpenAI vision blocks to Anthropic's image shape.

    A plain string passes through unchanged - Anthropic accepts bare string
    content for a text-only turn, same as OpenAI does.
    """
    if isinstance(content, str) or content is None:
        return content or ""
    blocks: list[dict] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            blocks.append({"type": "text", "text": part.get("text", "")})
        elif part.get("type") == "image_url":
            url = (part.get("image_url") or {}).get("url", "")
            media_type, _, data = url.partition(",")
            # "data:<mime>;base64,<data>" - the part between "data:" and ";base64" is the mime type.
            mime = media_type.removeprefix("data:").removesuffix(";base64")
            if data:
                blocks.append(
                    {"type": "image", "source": {"type": "base64", "media_type": mime or "image/png", "data": data}}
                )
    return blocks


def _to_anthropic_assistant_content(message: dict) -> list[dict]:
    """An assistant turn's content: prior text plus any tool calls it made."""
    blocks: list[dict] = []
    content = message.get("content")
    text = message_text(content) if content else ""
    if text:
        blocks.append({"type": "text", "text": text})
    for call in message.get("tool_calls") or []:
        function = call.get("function", {})
        try:
            arguments = json.loads(function.get("arguments") or "{}")
        except json.JSONDecodeError:
            arguments = {}
        blocks.append(
            {
                "type": "tool_use",
                "id": call.get("id", ""),
                "name": function.get("name", ""),
                "input": arguments,
            }
        )
    return blocks or [{"type": "text", "text": ""}]


def _kept_block(block: Any) -> dict | None:
    """One block of Claude's turn as it goes back to the API; None for a kind north does not send back."""
    if block.type == "thinking":
        return {"type": "thinking", "thinking": block.thinking, "signature": block.signature}
    if block.type == "redacted_thinking":
        return {"type": "redacted_thinking", "data": block.data}
    if block.type == "text":
        return {"type": "text", "text": block.text}
    if block.type == "tool_use":
        return {"type": "tool_use", "id": block.id, "name": block.name, "input": dict(block.input or {})}
    return None


def _turn_to_keep(message: Any) -> list[dict] | None:
    """Claude's turn exactly as it wrote it, when it thought and then called a tool; else None.

    The whole turn, not only its thinking: a block's signature covers what came before
    it, and text between two thinking blocks is part of that.
    """
    blocks = [_kept_block(block) for block in message.content]
    if any(block is None for block in blocks):
        return None
    kept = [block for block in blocks if block is not None]
    kinds = {block["type"] for block in kept}
    return kept if kinds & {"thinking", "redacted_thinking"} and "tool_use" in kinds else None


def _tool_ids(content: list[dict]) -> list[str]:
    return [block["id"] for block in content if block["type"] == "tool_use"]


def _is_tool_result_message(message: dict) -> bool:
    content = message.get("content")
    return (
        message.get("role") == "user"
        and isinstance(content, list)
        and bool(content)
        and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    )


def _to_anthropic_messages(messages: list[dict]) -> tuple[str, list[dict]]:
    """Translate one OpenAI-format transcript into (system_text, anthropic_messages).

    The leading system message becomes the top-level `system` field. A later
    one (the agent loop's soft-budget nudge) arrives as a user note in its place
    (see `system_notes_in_place`): Anthropic's own mid-conversation system role
    is not supported on every current Claude model, and merging it into `system`
    would change the cached start of the prompt.

    Adjacent OpenAI `tool` messages must merge into a single Anthropic user
    message: the API rejects a `tool_use` turn whose `tool_result`s are split
    across more than one following message.
    """
    system_parts: list[str] = []
    out: list[dict] = []
    for message in system_notes_in_place(messages):
        role = message.get("role")
        if role == "system":
            system_parts.append(message_text(message.get("content")))
            continue
        if role == "user":
            out.append({"role": "user", "content": _to_anthropic_user_content(message.get("content"))})
            continue
        if role == "assistant":
            out.append({"role": "assistant", "content": _to_anthropic_assistant_content(message)})
            continue
        if role == "tool":
            block = {
                "type": "tool_result",
                "tool_use_id": message.get("tool_call_id", ""),
                "content": message_text(message.get("content")),
            }
            if out and _is_tool_result_message(out[-1]):
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
            continue
        logger.debug("Anthropic provider: dropping message with unrecognised role %r", role)
    return "\n\n".join(p for p in system_parts if p), out


def _conversation_cache(messages: list[dict], uncached_tail: int) -> dict[str, Any]:
    """Mark where the cached conversation ends; returns the request fields that say so.

    With no *uncached_tail*, the top-level marker: the API caches up to the last message. The last
    *uncached_tail* messages are new text on every call (`ToolCallRequest.uncached_tail`), and Claude reads
    a cached conversation only up to where an earlier call ended it. An entry that ends after such a message
    is written at 1.25x input and never read, and the next call reads nothing of the conversation. The
    marker then goes on the last block before those messages that can hold one.
    """
    if not uncached_tail:
        return {"cache_control": _CACHED}
    for message in reversed(messages[: len(messages) - uncached_tail]):
        content = message["content"]
        # A new list and a new block: a turn north kept (`_with_kept_thinking`) is sent again as it is.
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else list(content)
        for index in reversed(range(len(blocks))):
            if blocks[index]["type"] in _HOLDS_CACHE_MARKER and blocks[index].get("text") != "":
                blocks[index] = {**blocks[index], "cache_control": _CACHED}
                message["content"] = blocks
                return {}
    return {}


def _to_anthropic_tools(tools: list[dict]) -> list[dict]:
    """OpenAI function-calling defs -> Anthropic's flat name/description/input_schema shape."""
    out = []
    for tool in tools:
        function = tool.get("function", tool)
        out.append(
            {
                "name": function.get("name", ""),
                "description": function.get("description", ""),
                "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
            }
        )
    return out


# ---------------------------------------------------------------------- #
# Response translation: Anthropic Message -> this codebase's response shapes.
# ---------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Usage:
    # The whole prompt, as every other provider reports it. Anthropic's
    # input_tokens is only the part read neither from nor into the cache, so
    # with caching on it would read as a few hundred tokens of a 30k prompt and
    # the agent loop, which compacts by prompt size, would never compact.
    tokens_in: int
    tokens_out: int
    cached_tokens: int
    cache_write_tokens: int
    long_write_tokens: int = 0  # the part of cache_write_tokens written for an hour

    @property
    def uncached_tokens(self) -> int:
        return self.tokens_in - self.cached_tokens - self.cache_write_tokens


def _usage_fields(usage: Any) -> _Usage:
    cached = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
    written = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
    by_ttl = getattr(usage, "cache_creation", None)
    long_written = int(getattr(by_ttl, "ephemeral_1h_input_tokens", 0) or 0) if by_ttl is not None else 0
    return _Usage(
        tokens_in=int(getattr(usage, "input_tokens", 0) or 0) + cached + written,
        tokens_out=int(getattr(usage, "output_tokens", 0) or 0),
        cached_tokens=cached,
        cache_write_tokens=written,
        long_write_tokens=min(long_written, written),
    )


def _cost_usd(usage: _Usage, model_id: str) -> float | None:
    """What one call cost in USD, each token class at its own rate; None when the model is unpriced."""
    long_prompt = _LONG_PROMPT_PRICES.get(model_id)
    if long_prompt is not None and usage.tokens_in > long_prompt[0]:
        rates: _Rates | None = long_prompt[1]
    else:
        rates = _PRICES.get(model_id)
    if rates is None:
        return None
    per_million = (
        usage.uncached_tokens * rates.input
        + usage.cached_tokens * rates.cache_read
        + (usage.cache_write_tokens - usage.long_write_tokens) * rates.cache_write
        + usage.long_write_tokens * rates.cache_write_long
        + usage.tokens_out * rates.output
    )
    return per_million / 1_000_000


def _cost_fields(usage: _Usage, model_id: str) -> dict[str, Any]:
    """The usage and cost fields every response from this provider carries."""
    cost = _cost_usd(usage, model_id)
    return {
        "cost_usd": cost or 0.0,
        "priced": cost is not None,
        "tokens_in": usage.tokens_in,
        "tokens_out": usage.tokens_out,
        "cached_tokens": usage.cached_tokens,
        "cache_write_tokens": usage.cache_write_tokens,
    }


def _takes_adaptive_thinking(model: Any) -> bool:
    """Whether the Models API says *model* takes adaptive thinking. Older models reject it with a 400."""
    capabilities = getattr(model, "capabilities", None)
    return capabilities is not None and bool(capabilities.thinking.types.adaptive.supported)


def _without_thinking(model: Any) -> dict[str, Any]:
    """What asks *model* not to think, as the Models API says it may be asked: thinking off, and low effort.

    Haiku 5.5 takes thinking off; Opus 5.5 and Sonnet 5.5 reject it with a 400 and get low effort alone.
    Read from the raw capabilities: the installed SDK has no field for "disabled" and keeps it as an extra.
    """
    capabilities = (model.to_dict() if hasattr(model, "to_dict") else {}).get("capabilities") or {}
    settings: dict[str, Any] = {}
    if ((capabilities.get("thinking") or {}).get("types") or {}).get("disabled", {}).get("supported"):
        settings["thinking"] = {"type": "disabled"}
    if ((capabilities.get("effort") or {}).get("low") or {}).get("supported"):
        settings["effort"] = "low"
    return settings


def _raise_if_degenerate(message: Any, model_id: str, provider_name: str) -> None:
    if message.stop_reason == "refusal":
        detail = getattr(message, "stop_details", None)
        category = getattr(detail, "category", None) if detail is not None else None
        raise ModelRefusedError(
            model_id,
            provider_name,
            status_code=200,
            body={"stop_reason": "refusal", "category": category},
        )
    if not message.content:
        raise ModelDegenerateError(model_id, provider_name, reason="empty response (no content blocks)")


def _tool_call_response(message: Any, model_id: str, provider_name: str) -> ToolCallResponse:
    _raise_if_degenerate(message, model_id, provider_name)
    calls: list[ToolCall] = []
    text_parts: list[str] = []
    thoughts: list[str] = []
    for block in message.content:
        if block.type == "tool_use":
            calls.append(ToolCall(name=block.name, call_id=block.id, params=dict(block.input or {})))
        elif block.type == "text":
            text_parts.append(block.text)
        elif block.type == "thinking":
            thoughts.append(block.thinking)
    usage = _cost_fields(_usage_fields(message.usage), model_id)
    reasoning = "".join(thoughts) or None
    if calls:
        return ToolCallResponse(
            type="tool_calls", calls=calls, content=None, model_used=model_id, reasoning=reasoning, **usage
        )
    content = "".join(text_parts)
    if not content:
        raise ModelDegenerateError(model_id, provider_name, reason="empty completion text and no tool calls")
    return ToolCallResponse(
        type="message", calls=[], content=content, model_used=model_id, reasoning=reasoning, **usage
    )


# ---------------------------------------------------------------------- #
# Error translation: the anthropic SDK's typed exceptions -> this codebase's
# own typed exceptions, which ModelDispatcher/ChainWalk classify by scope
# (inference/failure.py). Chosen to match what OpenAICompatibleProvider's
# _raise_cooldown_status does for the same HTTP codes, so a Claude failure is
# scoped the same way a same-shaped failure from any other provider would be.
# ---------------------------------------------------------------------- #


def _reraise_as_north_error(exc: Exception, model_id: str, provider_name: str) -> None:
    """Translate an anthropic SDK exception and raise its north equivalent. Always raises."""
    if isinstance(exc, anthropic.AuthenticationError):
        raise ProviderAuthError(f"{provider_name} returned 401 - provider auth failed") from exc
    if isinstance(exc, anthropic.PermissionDeniedError):
        # Anthropic's content/policy declines surface as stop_reason "refusal"
        # on a 200, not as an HTTP 403 - so a 403 here is an entitlement
        # problem (org/key lacks access to this model, account suspended),
        # the same shape OpenAICompatibleProvider treats as billing.
        raise PaymentRequiredError(model_id, provider_name, status_code=403) from exc
    if isinstance(exc, anthropic.NotFoundError):
        raise ModelNotFoundError(model_id, provider_name, status_code=404) from exc
    if isinstance(exc, anthropic.RateLimitError):
        retry_after = None
        header = getattr(getattr(exc, "response", None), "headers", {}).get("retry-after")
        if header is not None:
            try:
                retry_after = float(header)
            except (TypeError, ValueError):
                retry_after = None
        raise ModelRateLimitedError(model_id, provider_name, retry_after=retry_after, status_code=429) from exc
    if isinstance(exc, anthropic.APIStatusError):
        if exc.status_code >= 500:
            raise ProviderUnavailableError(
                f"{provider_name} returned {exc.status_code} - gateway/server outage"
            ) from exc
        raise error_for_status(
            f"{provider_name} returned {exc.status_code} for {model_id}: {str(exc)[:200]}", exc.status_code, exc.body
        ) from exc
    if isinstance(exc, anthropic.APIConnectionError):
        raise ProviderUnavailableError(f"Connection to {provider_name} failed: {exc}") from exc
    raise InferenceError(f"{provider_name} request failed for {model_id}: {exc}") from exc


class AnthropicProvider:
    """Claude provider: completions and tool calls via the official Anthropic SDK.

    No embeddings, no transcription - Claude does not serve either, so those
    two Provider methods exist only to raise a clear "not supported" error
    rather than silently returning nothing.
    """

    def __init__(self, api_key: str) -> None:
        self.name = "anthropic"
        self._client = anthropic.AsyncAnthropic(api_key=api_key)
        self._models: dict[str, ModelInfo] = {}
        self._adaptive_models: set[str] = set()
        # Per model, what asks it not to think (`_without_thinking`), for a request with thinking=False.
        self._no_thinking: dict[str, dict[str, Any]] = {}
        # Claude's turns by the conversation that led to them: see `_with_kept_thinking`.
        self._kept_turns: OrderedDict[str, list[dict]] = OrderedDict()

    def get_models(self) -> dict[str, ModelInfo]:
        return dict(self._models)

    async def refresh(self) -> None:
        """Fetch the live, account-accessible model list from the Models API.

        Context window comes from here (`max_input_tokens`); price does not -
        see `_PRICES` - the Models API does not publish it.
        """
        live: dict[str, ModelInfo] = {}
        adaptive: set[str] = set()
        no_thinking: dict[str, dict[str, Any]] = {}
        try:
            async for model in self._client.models.list():
                if _takes_adaptive_thinking(model):
                    adaptive.add(model.id)
                no_thinking[model.id] = _without_thinking(model)
                price, price_known = _model_price(model.id)
                context_window = int(getattr(model, "max_input_tokens", 0) or 200_000)
                live[model.id] = ModelInfo(
                    model_id=model.id,
                    provider_name=self.name,
                    capabilities=frozenset(
                        {ModelCapability.COMPLETION, ModelCapability.TOOL_CALLS, ModelCapability.VISION}
                    ),
                    context_window=context_window,
                    cost_per_token=price,
                    base_quality=quality_from_cost(price),
                    price_known=price_known,
                )
        except anthropic.APIConnectionError as e:
            raise PoolRefreshError(f"Anthropic models.list() request failed: {e}") from e
        except anthropic.APIStatusError as e:
            raise PoolRefreshError(f"Anthropic models.list() returned {e.status_code}") from e

        if live:
            self._models = live
            self._adaptive_models = adaptive
            self._no_thinking = no_thinking

    async def complete(self, model_id: str, request: CompletionRequest) -> CompletionResponse:
        # Sampling params (temperature/top_p/top_k) are not passed: current
        # Claude models (Opus 5, Sonnet 5, Fable 5/5.1) reject them outright,
        # and the installed SDK no longer even types `temperature` as a
        # messages.create() parameter - confirmed against the installed
        # package rather than assumed. request.temperature is silently
        # ignored for this provider only.
        kwargs: dict[str, Any] = {}
        if request.wants_json and request.response_schema is None:
            kwargs["system"] = "Respond with valid JSON only - no prose before or after it."
        schema = request.structured_schema
        if schema is not None:
            kwargs["output_config"] = {"format": {"type": "json_schema", "schema": schema["schema"]}}
        if request.thinking is False:
            quiet = self._no_thinking.get(model_id, {})
            if "thinking" in quiet:
                kwargs["thinking"] = quiet["thinking"]
            if "effort" in quiet:
                kwargs.setdefault("output_config", {})["effort"] = quiet["effort"]
        try:
            message = await self._client.messages.create(
                model=model_id,
                max_tokens=request.max_tokens or _DEFAULT_MAX_TOKENS_COMPLETE,
                messages=[{"role": "user", "content": request.prompt}],
                **kwargs,
            )
        except anthropic.APIError as e:
            _reraise_as_north_error(e, model_id, self.name)
            raise  # unreachable - _reraise_as_north_error always raises
        _raise_if_degenerate(message, model_id, self.name)
        text = "".join(b.text for b in message.content if b.type == "text")
        if not text:
            raise ModelDegenerateError(model_id, self.name, reason="empty completion text")
        return CompletionResponse(
            text=text, model_used=model_id, **_cost_fields(_usage_fields(message.usage), model_id)
        )

    async def complete_with_tools(
        self,
        model_id: str,
        request: ToolCallRequest,
        token_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> ToolCallResponse:
        system, messages = _to_anthropic_messages(request.messages)
        # Every step of an agent run resends the tools, the system prompt and the
        # history so far. Sent without a cache marker, none of it was ever read
        # from cache: 851 calls in the issue #76 test, 0 cached tokens, and a
        # "17 x 23" cost 27.6k input tokens a step. The marker on the system
        # prompt caches tools and system for an hour, for every step and every
        # task; the conversation's marker caches it for 5 minutes, and moves
        # with it (see `_conversation_cache`).
        kwargs: dict[str, Any] = {}
        if system:
            kwargs["system"] = [{"type": "text", "text": system, "cache_control": _CACHED_LONG}]
        if request.tools:
            kwargs["tools"] = _to_anthropic_tools(request.tools)
        if model_id in self._adaptive_models:
            kwargs["thinking"] = _THINKING
        tools = kwargs.get("tools")
        key, kept = self._with_kept_thinking(model_id, system, tools, messages)
        # After the turns are matched: a marker inside a message would change what each turn is kept under.
        kwargs.update(_conversation_cache(messages, request.uncached_tail))
        try:
            try:
                message = await self._stream_turn(model_id, messages, kwargs, token_callback)
            except anthropic.BadRequestError as e:
                if not kept or _BOUND_ELSEWHERE not in str(e):
                    raise
                # Only reachable if the API sees a change north's own check did not.
                # Its documented recovery: the same turns without the thinking, once.
                logger.warning("Claude refused the thinking north kept for %s; sending the turns without it", model_id)
                for used in kept:
                    self._kept_turns.pop(used, None)
                _, messages = _to_anthropic_messages(request.messages)
                key, _ = self._with_kept_thinking(model_id, system, tools, messages)
                kwargs.update(_conversation_cache(messages, request.uncached_tail))
                message = await self._stream_turn(model_id, messages, kwargs, token_callback)
        except anthropic.APIError as e:
            _reraise_as_north_error(e, model_id, self.name)
            raise  # unreachable
        response = _tool_call_response(message, model_id, self.name)
        self._keep_turn(key, message)
        return response

    def _with_kept_thinking(
        self, model_id: str, system: str, tools: list[dict] | None, messages: list[dict]
    ) -> tuple[str, list[str]]:
        """Put Claude's own turns back into *messages* where the conversation before them is unchanged.

        North's transcript has no place for thinking (other providers read it too), so
        each turn is kept here under a hash of the model, system prompt, tools and every
        message before it. A turn goes back only when that hash still matches, which is
        the API's own rule for a thinking block: compacting history, or a tool list that
        changed, makes the hashes differ, and from there on the turns go back without
        thinking rather than failing the request.

        Returns the key for the turn this request will produce, and the keys used.
        """
        seen = hashlib.sha256(json.dumps([model_id, system, tools], sort_keys=True, default=str).encode())
        used: list[str] = []
        for message in messages:
            if message["role"] == "assistant":
                key = seen.hexdigest()
                kept = self._kept_turns.get(key)
                if kept is not None and _tool_ids(kept) == _tool_ids(message["content"]):
                    message["content"] = kept
                    self._kept_turns.move_to_end(key)
                    used.append(key)
            seen.update(json.dumps(message, sort_keys=True, default=str).encode())
        return seen.hexdigest(), used

    def _keep_turn(self, key: str, message: Any) -> None:
        turn = _turn_to_keep(message)
        if turn is None:
            return
        self._kept_turns[key] = turn
        self._kept_turns.move_to_end(key)
        while len(self._kept_turns) > _MAX_KEPT_TURNS:
            self._kept_turns.popitem(last=False)

    async def _stream_turn(
        self,
        model_id: str,
        messages: list[dict],
        kwargs: dict[str, Any],
        token_callback: Callable[[str], Awaitable[None]] | None,
    ) -> Any:
        """One streamed turn. Thinking goes to *token_callback* inside <thought> tags, as other providers send it."""
        in_thought = False
        # messages/tools are plain dicts built by the translators above, matching
        # how ToolCallRequest.messages/.tools arrive (see the module docstring) -
        # the same "wire format as dict, not as the SDK's TypedDicts" choice this
        # codebase makes for every provider.
        async with self._client.messages.stream(
            model=model_id,
            max_tokens=_DEFAULT_MAX_TOKENS_TOOLS,
            messages=messages,  # type: ignore[arg-type]
            **kwargs,
        ) as stream:
            async for event in stream:
                if event.type != "content_block_delta" or token_callback is None:
                    continue
                if event.delta.type == "thinking_delta":
                    if not in_thought:
                        in_thought = True
                        await token_callback("<thought>")
                    await token_callback(event.delta.thinking)
                elif event.delta.type == "text_delta":
                    if in_thought:
                        in_thought = False
                        await token_callback("</thought>")
                    await token_callback(event.delta.text)
            if in_thought and token_callback is not None:
                await token_callback("</thought>")
            return await stream.get_final_message()

    async def embed(self, model_id: str, request: EmbedRequest) -> EmbedResponse:
        raise InferenceError(f"{self.name} does not support embeddings")

    async def transcribe(self, model_id: str, request: TranscriptionRequest) -> TranscriptionResponse:
        raise TranscriptionError(f"{self.name} does not support transcription")
