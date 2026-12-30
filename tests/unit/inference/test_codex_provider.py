from __future__ import annotations

import asyncio
import base64
import json
import stat
import time
import urllib.parse

import httpx
import pytest

from inference.auth import ApiKeyCredentialProvider
from inference.codex_auth import CodexCredentialProvider, CodexToken, CodexTokenStore
from inference.exceptions import InferenceError, ProviderAuthError
from inference.factory import build_router
from inference.models import CompletionRequest, ToolCallRequest
from inference.providers.openai_codex import OpenAICodexProvider, _aiter_response_events, _message_items
from inference.registry import AuthKind, get_provider_definition


def _jwt(account_id: str) -> str:
    payload = (
        base64.urlsafe_b64encode(
            json.dumps({"https://api.openai.com/auth": {"chatgpt_account_id": account_id}}).encode()
        )
        .rstrip(b"=")
        .decode()
    )
    return f"header.{payload}.signature"


def _sse(*events: dict) -> bytes:
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()


class _LineResponse:
    def __init__(self, lines):
        self._lines = lines

    async def aiter_lines(self):
        for delay, line in self._lines:
            await asyncio.sleep(delay)
            yield line


@pytest.mark.asyncio
async def test_codex_stream_keepalives_do_not_reset_progress_watchdog(monkeypatch) -> None:
    monkeypatch.setattr("inference.providers.openai_codex.SSE_CHUNK_TIMEOUT_SECONDS", 0.1)
    response = _LineResponse(
        [
            (0, 'data: {"type":"response.in_progress"}'),
            (0.04, ": keepalive"),
            (0.08, 'data: {"type":"response.in_progress"}'),
        ]
    )

    with pytest.raises(InferenceError, match="stream stalled"):
        _ = [event async for event in _aiter_response_events(response)]


@pytest.mark.asyncio
async def test_codex_stream_model_output_resets_progress_watchdog(monkeypatch) -> None:
    monkeypatch.setattr("inference.providers.openai_codex.SSE_CHUNK_TIMEOUT_SECONDS", 0.1)
    response = _LineResponse(
        [
            (0, 'data: {"type":"response.created"}'),
            (0.04, 'data: {"type":"response.output_text.delta","delta":"hi"}'),
            (0.04, 'data: {"type":"response.completed"}'),
        ]
    )

    events = [event async for event in _aiter_response_events(response)]

    assert [event["type"] for event in events] == [
        "response.created",
        "response.output_text.delta",
        "response.completed",
    ]


def test_token_store_round_trip_is_private(tmp_path) -> None:
    store = CodexTokenStore(tmp_path / "credentials" / "codex.json")
    token = CodexToken("access", "refresh", time.time() + 3600, "acct")
    store.save(token)

    assert store.load() == token
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.path.parent.stat().st_mode) == 0o700


@pytest.mark.asyncio
async def test_credentials_require_login(tmp_path) -> None:
    credentials = CodexCredentialProvider(CodexTokenStore(tmp_path / "missing.json"))
    with pytest.raises(ProviderAuthError, match="north auth login"):
        await credentials.get_auth()


@pytest.mark.asyncio
async def test_credentials_refresh_expired_token_and_preserve_rotated_token(tmp_path) -> None:
    store = CodexTokenStore(tmp_path / "codex.json")
    store.save(CodexToken("old", "old-refresh", time.time() - 1, "old-account"))

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/oauth/token"
        assert b"grant_type=refresh_token" in await request.aread()
        return httpx.Response(
            200,
            json={
                "access_token": _jwt("new-account"),
                "refresh_token": "new-refresh",
                "expires_in": 7200,
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    credentials = CodexCredentialProvider(store, client=client)
    auth = await credentials.get_auth()

    assert auth.headers["Authorization"].startswith("Bearer header.")
    assert auth.headers["chatgpt-account-id"] == "new-account"
    assert store.load().refresh_token == "new-refresh"  # type: ignore[union-attr]
    await client.aclose()


@pytest.mark.asyncio
async def test_browser_login_validates_callback_and_exchanges_code(tmp_path, monkeypatch) -> None:
    store = CodexTokenStore(tmp_path / "codex.json")

    async def token_handler(request: httpx.Request) -> httpx.Response:
        form = urllib.parse.parse_qs((await request.aread()).decode())
        assert form["grant_type"] == ["authorization_code"]
        assert form["code"] == ["test-code"]
        assert form["code_verifier"][0]
        return httpx.Response(
            200,
            json={
                "access_token": _jwt("browser-account"),
                "refresh_token": "browser-refresh",
                "expires_in": 3600,
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(token_handler))

    class FakeCallbackServer:
        def __init__(self, *_args) -> None:
            self.future = None
            self.loop = None

        def serve_forever(self) -> None:
            while self.future is None or self.loop is None:
                time.sleep(0.001)
            self.loop.call_soon_threadsafe(self.future.set_result, "test-code")

        def shutdown(self) -> None:
            pass

        def server_close(self) -> None:
            pass

    seen_urls: list[str] = []
    monkeypatch.setattr("inference.codex_auth._CallbackServer", FakeCallbackServer)
    monkeypatch.setattr("inference.codex_auth.webbrowser.open", lambda url: seen_urls.append(url) or True)
    credentials = CodexCredentialProvider(store, client=client)
    status = await credentials.login()

    assert status.configured
    assert status.account_id == "browser-account"
    authorization_query = urllib.parse.parse_qs(urllib.parse.urlparse(seen_urls[0]).query)
    assert authorization_query["code_challenge_method"] == ["S256"]
    assert authorization_query["state"][0]
    assert store.load().refresh_token == "browser-refresh"  # type: ignore[union-attr]
    await client.aclose()


def test_registry_normalizes_codex_name() -> None:
    definition = get_provider_definition("openai-codex")
    assert definition.id == "openai_codex"
    assert definition.auth_kind is AuthKind.OAUTH_PKCE


def test_factory_activates_codex_from_north_owned_token(tmp_path, move_north_home) -> None:
    move_north_home(tmp_path)
    CodexTokenStore().save(CodexToken("access", "refresh", time.time() + 3600, "account"))

    router = build_router(openrouter_api_key="")

    names = [provider.name for provider in router._providers]
    # A saved token is enough to activate Codex with no API key configured.
    assert "openai_codex" in names
    # The local embedding provider needs no credential, so it is always present;
    # it serves no chat models and does not affect completion routing.
    assert names == ["local", "openai_codex"]


def test_message_conversion_preserves_tool_call_continuity() -> None:
    items = _message_items(
        [
            {"role": "system", "content": "Be concise"},
            {"role": "user", "content": "Check it"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-1",
                        "function": {"name": "shell", "arguments": '{"cmd":"pwd"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call-1", "content": "/tmp/project"},
        ]
    )

    assert items[0] == {"role": "developer", "content": [{"type": "input_text", "text": "Be concise"}]}
    assert items[2] == {
        "type": "function_call",
        "call_id": "call-1",
        "name": "shell",
        "arguments": '{"cmd":"pwd"}',
    }
    assert items[3] == {
        "type": "function_call_output",
        "call_id": "call-1",
        "output": "/tmp/project",
    }


@pytest.mark.asyncio
async def test_codex_completion_parses_sse_and_usage() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer token"
        assert request.headers["x-client-request-id"].startswith("run-1:")
        body = json.loads(await request.aread())
        assert body["store"] is False
        assert body["input"][0]["content"][0]["text"] == "hello"
        return httpx.Response(
            200,
            headers={"x-request-id": "req-1", "x-ratelimit-remaining-requests": "9"},
            content=_sse(
                {
                    "type": "response.created",
                    "sequence_number": 1,
                    "response": {"id": "resp-1", "conversation": {"id": "conv-1"}},
                },
                {"type": "response.output_text.delta", "delta": "Hello"},
                {"type": "response.output_text.delta", "delta": " there"},
                {
                    "type": "response.completed",
                    "sequence_number": 4,
                    "response": {
                        "id": "resp-1",
                        "model": "codex-model",
                        "output": [{"id": "msg-1", "type": "message", "content": []}],
                        "usage": {"input_tokens": 3, "output_tokens": 2},
                    },
                },
            ),
        )

    client = httpx.AsyncClient(base_url="https://example.test", transport=httpx.MockTransport(handler))
    provider = OpenAICodexProvider(ApiKeyCredentialProvider("test", "token"), client=client)
    response = await provider.complete(
        "codex-model",
        CompletionRequest(prompt="hello", component="test", run_id="run-1"),
    )

    assert response.text == "Hello there"
    assert response.tokens_in == 3
    assert response.tokens_out == 2
    assert response.provider_metadata["response_id"] == "resp-1"
    assert response.provider_metadata["conversation_id"] == "conv-1"
    assert response.provider_metadata["item_ids"] == ["msg-1"]
    assert response.provider_metadata["output_items"] == [{"id": "msg-1", "type": "message"}]
    assert response.provider_metadata["last_sequence_number"] == 4
    assert response.provider_metadata["request_id"] == "req-1"
    assert response.provider_metadata["rate_limits"]["x-ratelimit-remaining-requests"] == "9"
    assert response.provider_metadata["stored_remotely"] is False
    await client.aclose()


@pytest.mark.asyncio
async def test_codex_tool_stream_normalizes_function_call() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(await request.aread())
        assert body["tools"][0]["name"] == "read_file"
        return httpx.Response(
            200,
            content=_sse(
                {
                    "type": "response.output_item.added",
                    "item": {"id": "item-1", "type": "function_call", "call_id": "call-1", "name": "read_file"},
                },
                {"type": "response.function_call_arguments.delta", "item_id": "item-1", "delta": '{"path":'},
                {"type": "response.function_call_arguments.delta", "item_id": "item-1", "delta": '"README.md"}'},
                {
                    "type": "response.completed",
                    "response": {"model": "codex-model", "usage": {"input_tokens": 10, "output_tokens": 4}},
                },
            ),
        )

    client = httpx.AsyncClient(base_url="https://example.test", transport=httpx.MockTransport(handler))
    provider = OpenAICodexProvider(ApiKeyCredentialProvider("test", "token"), client=client)
    response = await provider.complete_with_tools(
        "codex-model",
        ToolCallRequest(
            messages=[{"role": "user", "content": "read it"}],
            tools=[{"name": "read_file", "parameters": {"type": "object"}}],
            component="test",
        ),
    )

    assert response.type == "tool_calls"
    assert response.calls[0].name == "read_file"
    assert response.calls[0].call_id == "call-1"
    assert response.calls[0].params == {"path": "README.md"}
    await client.aclose()


def _ok_sse() -> bytes:
    return _sse(
        {"type": "response.output_text.delta", "delta": "{}"},
        {
            "type": "response.completed",
            "response": {"id": "r", "model": "codex-model", "output": [], "usage": {}},
        },
    )


async def _capture_body(request: CompletionRequest) -> dict:
    """Run one completion against a mock transport and return the body sent."""
    sent: dict = {}

    async def handler(http_request: httpx.Request) -> httpx.Response:
        sent.update(json.loads(await http_request.aread()))
        return httpx.Response(200, content=_ok_sse())

    client = httpx.AsyncClient(base_url="https://example.test", transport=httpx.MockTransport(handler))
    provider = OpenAICodexProvider(ApiKeyCredentialProvider("test", "token"), client=client)
    await provider.complete("codex-model", request)
    await client.aclose()
    return sent


@pytest.mark.asyncio
async def test_a_bare_json_schema_is_sent_in_the_shape_responses_expects() -> None:
    """A bare schema carries its own "type": "object".

    Spreading the raw field overwrote "type": "json_schema" with it, and Codex
    answered every schema-enforced request with 400 Bad Request. The router read
    that as the model being unable to do structured output, so it routed every
    such part away from the subscription - which is how bootstrap ended up
    running entirely on free models.
    """
    bare_schema = {
        "type": "object",
        "title": "extraction",
        "properties": {"facts": {"type": "array", "items": {"type": "string"}}},
        "required": ["facts"],
    }
    body = await _capture_body(CompletionRequest(prompt="hi", component="bootstrap", response_schema=bare_schema))

    fmt = body["text"]["format"]
    assert fmt["type"] == "json_schema", "the schema's own type must never overwrite the format type"
    assert fmt["schema"] == bare_schema, "the schema belongs nested under 'schema', not spread"
    assert fmt["name"], "Responses requires a name alongside the schema"


@pytest.mark.asyncio
async def test_an_already_wrapped_schema_is_passed_through() -> None:
    wrapped = {"name": "answer", "schema": {"type": "object", "properties": {}}, "strict": True}
    fmt = (await _capture_body(CompletionRequest(prompt="hi", component="critic", response_schema=wrapped)))["text"][
        "format"
    ]

    assert fmt == {"type": "json_schema", **wrapped}


@pytest.mark.asyncio
async def test_json_mode_still_asks_for_a_plain_json_object() -> None:
    """The unenforced path was never broken and must stay as it is."""
    body = await _capture_body(CompletionRequest(prompt="hi", component="planner", json_mode=True))
    assert body["text"]["format"] == {"type": "json_object"}


@pytest.mark.asyncio
async def test_an_unstructured_request_asks_for_no_format_at_all() -> None:
    body = await _capture_body(CompletionRequest(prompt="hi", component="coder"))
    assert "text" not in body


def _limited(status_body: dict | None, headers: dict | None = None):
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers=headers or {}, json=status_body)

    client = httpx.AsyncClient(base_url="https://example.test", transport=httpx.MockTransport(handler))
    return OpenAICodexProvider(ApiKeyCredentialProvider("test", "token"), client=client)


@pytest.mark.asyncio
async def test_a_plan_usage_limit_carries_the_reset_codex_reported() -> None:
    """North retried every minute for hours; Codex had said when it resets."""
    from inference.exceptions import ModelRateLimitedError

    body = {"error": {"type": "usage_limit_reached", "resets_at": int(time.time()) + 10879, "resets_in_seconds": 10879}}
    with pytest.raises(ModelRateLimitedError) as raised:
        await _limited(body).complete("codex-model", CompletionRequest(prompt="hi", component="test"))
    assert raised.value.retry_after == 10879


@pytest.mark.asyncio
async def test_the_full_window_header_is_used_when_the_body_has_no_reset() -> None:
    from inference.exceptions import ModelRateLimitedError

    headers = {
        "x-codex-primary-used-percent": "0",
        "x-codex-primary-reset-after-seconds": "18000",
        "x-codex-secondary-used-percent": "100",
        "x-codex-secondary-reset-after-seconds": "10880",
    }
    with pytest.raises(ModelRateLimitedError) as raised:
        await _limited({"error": {"type": "rate_limit"}}, headers).complete(
            "codex-model", CompletionRequest(prompt="hi", component="test")
        )
    assert raised.value.retry_after == 10880


@pytest.mark.asyncio
async def test_spent_credits_need_billing_not_a_timer() -> None:
    from inference.exceptions import PaymentRequiredError

    with pytest.raises(PaymentRequiredError):
        await _limited({"error": {"code": "credit_balance_exhausted"}}).complete(
            "codex-model", CompletionRequest(prompt="hi", component="test")
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("run_id", "cache_key", "session"),
    [
        ("run-7", None, "run-7"),
        (None, None, None),
        (None, "north-planner", "north-planner"),  # the planner: 0-4% cached, 95% with one key
        ("run-7", "north-planner", "run-7"),
    ],
)
async def test_a_run_names_its_session_so_codex_reuses_the_cached_prefix(run_id, cache_key, session) -> None:
    """Without the header every step of a run was re-sent uncached (0% on a 4-step task)."""
    seen: list[str | None] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("session_id"))
        return httpx.Response(
            200,
            content=_sse(
                {"type": "response.output_text.delta", "delta": "ok"},
                {
                    "type": "response.completed",
                    "response": {
                        "id": "r",
                        "model": "m",
                        "output": [],
                        "usage": {"input_tokens": 1, "output_tokens": 1},
                    },
                },
            ),
        )

    client = httpx.AsyncClient(base_url="https://example.test", transport=httpx.MockTransport(handler))
    provider = OpenAICodexProvider(ApiKeyCredentialProvider("test", "token"), client=client)
    await provider.complete("m", CompletionRequest(prompt="hi", component="test", run_id=run_id, cache_key=cache_key))
    await client.aclose()

    assert seen == [session]


def test_a_mid_run_system_note_leaves_the_system_prompt_and_earlier_items_unchanged() -> None:
    """Merged into the system prompt, the note cost the cache of everything after it: 2,816 of ~7,200 reused."""
    before = [
        {"role": "system", "content": "Be concise"},
        {"role": "user", "content": "Check it"},
        {"role": "assistant", "content": "Checking"},
    ]
    items = _message_items(before)
    next_items = _message_items([*before, {"role": "system", "content": "Budget reached."}])

    assert items[0] == {"role": "developer", "content": [{"type": "input_text", "text": "Be concise"}]}
    assert next_items[: len(items)] == items
    assert next_items[len(items) :] == [
        {"role": "user", "content": [{"type": "input_text", "text": "[System note] Budget reached."}]}
    ]


@pytest.mark.asyncio
async def test_the_system_prompt_is_the_first_input_message_and_not_the_instructions_field() -> None:
    """Models from GPT-6.2 put `instructions` after `input`, where nothing is read from the cache.

    On gpt-6.3-astra the second call of a session left 2,934 of 12,662 tokens unread with the field,
    and 90 of 13,146 with the first message (experiments/codex_prompt_cache/instructions_place.py).
    """
    sent: dict = {}

    async def handler(http_request: httpx.Request) -> httpx.Response:
        sent.update(json.loads(await http_request.aread()))
        return httpx.Response(200, content=_ok_sse())

    client = httpx.AsyncClient(base_url="https://example.test", transport=httpx.MockTransport(handler))
    provider = OpenAICodexProvider(ApiKeyCredentialProvider("test", "token"), client=client)
    await provider.complete_with_tools(
        "codex-model",
        ToolCallRequest(
            messages=[
                {"role": "system", "content": "Be concise"},
                {"role": "system", "content": "Use the tools."},
                {"role": "user", "content": "read it"},
            ],
            tools=[{"name": "read_file", "parameters": {"type": "object"}}],
            component="test",
        ),
    )
    await client.aclose()

    assert "instructions" not in sent
    assert sent["input"] == [
        {"role": "developer", "content": [{"type": "input_text", "text": "Be concise\n\nUse the tools."}]},
        {"role": "user", "content": [{"type": "input_text", "text": "read it"}]},
    ]
