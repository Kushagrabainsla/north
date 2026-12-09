"""Models on a server on this computer: llama-server, Ollama and LM Studio.

The llama-server replies are the ones llama.cpp b12977 gave on 2026-12-09 for
Qwen3.5-9B started with ``-c 32768``. The Ollama and LM Studio replies follow
their API docs. The context a server loaded a model with is the point of most
tests here: a longer prompt fails there, or Ollama cuts it without an error.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from inference.capability import ModelCapability as Cap
from inference.constants import LOCAL_WAIT_SECONDS, OLLAMA_DEFAULT_CONTEXT
from inference.exceptions import InferenceError, PoolRefreshError
from inference.facts.models import Endpoint, ModelFacts, Rank, fact
from inference.facts.sources.catalog import endpoints_from_models
from inference.models import CompletionRequest, ToolCallRequest
from inference.providers.local_models import LocalModelsProvider, LocalServerAddressError, server_root
from inference.registry import get_provider_definition
from inference.routing.chain import Candidate, Requirements, context_of, narrow

# ---- what the servers say ----

_LLAMA_MODELS = {
    "object": "list",
    "data": [
        {
            "id": "qwen3.5-9b",
            "object": "model",
            "owned_by": "llamacpp",
            "meta": {"n_ctx": 32768, "n_ctx_train": 262144, "n_params": 8953803264},
        }
    ],
}
_LLAMA_PROPS = {
    "default_generation_settings": {"n_ctx": 32768},
    "modalities": {"vision": False, "audio": False},
    "chat_template_caps": {"supports_tools": True, "supports_tool_calls": True},
}

_OLLAMA_MODELS = {
    "object": "list",
    "data": [
        {"id": "qwen3.5:9b", "object": "model"},
        {"id": "gemma4:12b", "object": "model"},
        {"id": "nomic-embed-text:latest", "object": "model"},
    ],
}
_OLLAMA_SHOW = {
    "qwen3.5:9b": {"capabilities": ["completion", "tools", "thinking"], "parameters": "temperature 0.6"},
    "gemma4:12b": {"capabilities": ["completion", "vision"], "parameters": "num_ctx 16384"},
    "nomic-embed-text:latest": {"capabilities": ["embedding"]},
}

_LM_STUDIO_MODELS = {
    "models": [
        {
            "type": "llm",
            "key": "qwen/qwen3.5-9b",
            "max_context_length": 262144,
            "loaded_instances": [{"id": "qwen/qwen3.5-9b", "config": {"context_length": 8192}}],
            "capabilities": {"vision": False, "trained_for_tool_use": True, "reasoning": {"default": "on"}},
        },
        {"type": "embedding", "key": "text-embedding-nomic", "loaded_instances": []},
    ]
}


def _sse(*chunks: dict) -> bytes:
    return "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks).encode() + b"data: [DONE]\n\n"


def _provider(handler, address: str = "http://localhost:8080") -> LocalModelsProvider:
    provider = LocalModelsProvider(address)
    root = server_root(address)
    transport = httpx.MockTransport(handler)
    provider._client = httpx.AsyncClient(base_url=f"{root}/v1", transport=transport)
    provider._server = httpx.AsyncClient(base_url=root, transport=transport)
    return provider


def _llama(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/v1/models":
        return httpx.Response(200, json=_LLAMA_MODELS)
    if request.url.path == "/props":
        return httpx.Response(200, json=_LLAMA_PROPS)
    return httpx.Response(404)


def _ollama(running: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json=_OLLAMA_MODELS)
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": running})
        if request.url.path == "/api/show":
            return httpx.Response(200, json=_OLLAMA_SHOW[json.loads(request.content)["model"]])
        return httpx.Response(404)

    return handler


def _lm_studio(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/v1/models":
        return httpx.Response(200, json={"data": [{"id": "qwen/qwen3.5-9b"}, {"id": "text-embedding-nomic"}]})
    if request.url.path == "/api/v1/models":
        return httpx.Response(200, json=_LM_STUDIO_MODELS)
    return httpx.Response(404)


# ---- the address ----


@pytest.mark.parametrize(
    ("address", "root"),
    [
        ("http://localhost:8080", "http://localhost:8080"),
        ("http://127.0.0.1:11434/v1", "http://127.0.0.1:11434"),
        ("http://[::1]:1234/v1/", "http://[::1]:1234"),
    ],
)
def test_an_address_on_this_computer_is_kept_without_its_v1(address: str, root: str) -> None:
    assert server_root(address) == root


@pytest.mark.parametrize(
    "address", ["http://192.168.1.20:8080", "https://example.com/v1", "localhost:8080", "ftp://localhost"]
)
def test_an_address_off_this_computer_is_refused(address: str) -> None:
    with pytest.raises(LocalServerAddressError):
        LocalModelsProvider(address)


async def test_a_server_without_a_key_gets_no_authorization_header() -> None:
    # "Bearer " with no key is an illegal header value: httpx refused every call to llama-server.
    request = httpx.Request("GET", "http://localhost:8080/v1/models")
    await LocalModelsProvider("http://localhost:8080")._authenticate_request(request)

    assert "authorization" not in request.headers


def test_a_saved_address_makes_the_provider_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    definition = get_provider_definition("local_models")
    monkeypatch.setenv("NORTH_LOCAL_MODELS_URL", "http://localhost:8080")

    assert definition.is_configured(object())
    assert isinstance(definition.build(definition.resolve_credential(object())), LocalModelsProvider)


# ---- what each server says about its models ----


async def test_llama_server_gives_the_context_it_was_started_with_and_tool_support() -> None:
    provider = _provider(_llama)
    await provider.refresh()

    model = provider.get_models()["qwen3.5-9b"]
    assert model.context_limit == 32768 and model.context_window == 32768
    assert {Cap.COMPLETION, Cap.TOOL_CALLS} <= model.capabilities and Cap.VISION not in model.capabilities
    assert model.cost_per_token == 0.0 and model.price_known  # free, not unpriced


async def test_ollama_gives_the_loaded_context_or_the_saved_one_or_its_default() -> None:
    provider = _provider(_ollama(running=[{"model": "qwen3.5:9b", "context_length": 65536}]))
    await provider.refresh()
    models = provider.get_models()

    assert models["qwen3.5:9b"].context_limit == 65536  # loaded: what Ollama says now
    assert models["gemma4:12b"].context_limit == 16384  # not loaded: the num_ctx it is saved with
    assert Cap.TOOL_CALLS not in models["gemma4:12b"].capabilities  # Ollama says no tools
    assert {Cap.TOOL_CALLS, Cap.REASONING} <= models["qwen3.5:9b"].capabilities
    assert models["nomic-embed-text:latest"].capabilities == frozenset()  # never sent a chat


async def test_ollama_without_a_loaded_or_saved_context_assumes_its_small_default() -> None:
    provider = _provider(_ollama(running=[]))
    await provider.refresh()

    # Ollama cuts a longer prompt without an error, so assuming more would lose the prompt's start.
    assert provider.get_models()["qwen3.5:9b"].context_limit == OLLAMA_DEFAULT_CONTEXT


async def test_an_ollama_model_keeps_the_context_it_was_seen_with_after_ollama_unloads_it() -> None:
    running = [{"model": "qwen3.5:9b", "context_length": 32768}]
    provider = _provider(_ollama(running))
    await provider.refresh()
    running.clear()  # Ollama unloads a model after five idle minutes
    await provider.refresh()

    assert provider.get_models()["qwen3.5:9b"].context_limit == 32768
    assert provider.get_models()["gemma4:12b"].context_limit == 16384


async def test_lm_studio_gives_the_loaded_context_and_leaves_out_embedding_models() -> None:
    provider = _provider(_lm_studio, "http://localhost:1234/v1")
    await provider.refresh()
    models = provider.get_models()

    assert models["qwen/qwen3.5-9b"].context_limit == 8192
    assert {Cap.TOOL_CALLS, Cap.REASONING} <= models["qwen/qwen3.5-9b"].capabilities
    assert Cap.COMPLETION not in models["text-embedding-nomic"].capabilities


async def test_a_server_that_does_not_answer_fails_the_refresh_with_its_address() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    with pytest.raises(PoolRefreshError, match="localhost:8080"):
        await _provider(down).refresh()


# ---- calls ----


async def test_a_tool_call_asks_for_token_counts_and_costs_nothing() -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        call = {"index": 0, "id": "c1", "function": {"name": "read_file", "arguments": '{"path": "a.py"}'}}
        return httpx.Response(
            200,
            content=_sse(
                {"choices": [{"delta": {"reasoning_content": "Read it."}}]},
                {"choices": [{"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]},
                {"choices": [], "usage": {"prompt_tokens": 900, "completion_tokens": 30}},
            ),
        )

    response = await _provider(handler).complete_with_tools(
        "qwen3.5-9b", ToolCallRequest(messages=[{"role": "user", "content": "read a.py"}], tools=[], component="t")
    )

    assert bodies[0]["stream_options"] == {"include_usage": True}
    assert response.calls[0].name == "read_file" and response.calls[0].params == {"path": "a.py"}
    assert (response.tokens_in, response.tokens_out, response.cost_usd) == (900, 30, 0.0)
    assert response.reasoning == "Read it."


async def test_a_plain_completion_does_not_ask_for_stream_options() -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}], "usage": {}})

    await _provider(handler).complete("qwen3.5-9b", CompletionRequest(prompt="hi", component="t"))

    assert "stream_options" not in bodies[0]  # a server may refuse it without "stream": true


def test_a_local_server_may_be_silent_for_as_long_as_it_takes_to_read_a_long_prompt() -> None:
    provider = LocalModelsProvider("http://localhost:8080")

    assert provider._stream_stall_seconds == LOCAL_WAIT_SECONDS
    assert provider._client.timeout.read == LOCAL_WAIT_SECONDS


async def test_a_first_token_later_than_a_hosted_providers_stall_limit_still_arrives() -> None:
    async def slow_stream():
        await asyncio.sleep(0.2)  # the model loads, then reads the prompt
        yield _sse({"choices": [{"delta": {"content": "done"}}]})

    provider = _provider(lambda request: httpx.Response(200, stream=_Stream(slow_stream())))
    provider._stream_stall_seconds = 1.0
    response = await provider.complete_with_tools("m", ToolCallRequest(messages=[], tools=[], component="t"))
    assert response.content == "done"

    provider = _provider(lambda request: httpx.Response(200, stream=_Stream(slow_stream())))
    provider._stream_stall_seconds = 0.05
    with pytest.raises(InferenceError, match="stalled"):
        await provider.complete_with_tools("m", ToolCallRequest(messages=[], tools=[], component="t"))


async def test_calls_run_one_at_a_time() -> None:
    in_flight = 0
    most = 0

    async def answer():
        nonlocal in_flight, most
        in_flight += 1
        most = max(most, in_flight)
        await asyncio.sleep(0.05)
        in_flight -= 1
        yield json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()

    provider = _provider(lambda request: httpx.Response(200, stream=_Stream(answer())))
    await asyncio.gather(*(provider.complete("m", CompletionRequest(prompt="hi", component="t")) for _ in range(3)))

    assert most == 1


class _Stream(httpx.AsyncByteStream):
    def __init__(self, chunks) -> None:
        self._chunks = chunks

    async def __aiter__(self):
        async for chunk in self._chunks:
            yield chunk


# ---- routing: a server's limit binds its endpoint only ----

_WHEN = fact(262_144, Rank.DECLARED, "openrouter", __import__("datetime").datetime(2026, 12, 9))


def _qwen(*endpoints: Endpoint) -> Candidate:
    return Candidate(ModelFacts("qwen3-5-9b", context_window=_WHEN), endpoints, 0.5)


_HOSTED = Endpoint("qwen3-5-9b", "openrouter", "qwen/qwen3.5-9b", 1e-7, 1e-7)
_LOCAL = Endpoint("qwen3-5-9b", "local_models", "qwen3.5:9b", 0.0, 0.0, context_window=32768, context_limit=32768)


def test_a_prompt_longer_than_the_servers_limit_goes_to_the_hosted_endpoint_of_the_same_model() -> None:
    chain = narrow([_qwen(_LOCAL, _HOSTED)], Requirements(min_context=50_000))

    assert [e.provider for e in chain[0].endpoints] == ["openrouter"]


def test_a_model_served_only_locally_is_not_offered_a_prompt_above_the_servers_limit() -> None:
    # The model supports 262K, the hosted catalog says so, and the server took 32K.
    assert context_of(_qwen(_LOCAL).facts, (_LOCAL,)) == 32768
    assert narrow([_qwen(_LOCAL)], Requirements(min_context=50_000)) == []
    assert narrow([_qwen(_LOCAL)], Requirements(min_context=20_000))[0].endpoints == (_LOCAL,)


async def test_the_limit_reaches_the_endpoint_and_the_compaction_window() -> None:
    from inference.dispatcher import ModelDispatcher

    provider = _provider(_llama)
    await provider.refresh()
    [endpoint] = endpoints_from_models(provider.get_models())
    assert endpoint.context_limit == 32768

    dispatcher = ModelDispatcher([provider])
    await dispatcher.refresh_catalog()
    assert dispatcher.get_context_window("qwen3.5-9b") == 32768
