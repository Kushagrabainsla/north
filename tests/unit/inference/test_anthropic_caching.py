"""An agent run's steps after the first read their prompt from Anthropic's cache.

Every step resends the tools, the system prompt and the history. North sent no
cache marker, so in the issue #76 test 851 calls read 0 tokens from cache and
each step of a trivial task paid for 27.6k input tokens again.

What makes a read possible is checked here: both markers are sent, and the
second step's prompt starts with exactly the first step's tools, system prompt
and messages. That a real second step reads from the cache was measured against
the API: see the commit that added this test.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

from inference.models import ToolCallRequest
from inference.providers.anthropic_provider import AnthropicProvider

_SYSTEM = "You are north's general agent. " * 200
_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file.",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        },
    }
]


class _Stream:
    def __init__(self, message: Any) -> None:
        self._message = message

    async def __aenter__(self) -> _Stream:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def __aiter__(self) -> _Stream:
        return self

    async def __anext__(self) -> Any:
        raise StopAsyncIteration

    async def get_final_message(self) -> Any:
        return self._message


class _Messages:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def stream(self, **kwargs: Any) -> _Stream:
        self.sent.append(copy.deepcopy(kwargs))
        usage = SimpleNamespace(
            input_tokens=10, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0
        )
        block = SimpleNamespace(type="text", text="done")
        return _Stream(SimpleNamespace(content=[block], usage=usage, stop_reason="end_turn", stop_details=None))


def _provider() -> tuple[AnthropicProvider, _Messages]:
    provider = AnthropicProvider(api_key="test-key")
    messages = _Messages()
    provider._client = SimpleNamespace(messages=messages)  # type: ignore[assignment]
    return provider, messages


async def _step(provider: AnthropicProvider, history: list[dict], uncached_tail: int = 0) -> None:
    request = ToolCallRequest(messages=history, tools=_TOOLS, component="general", uncached_tail=uncached_tail)
    await provider.complete_with_tools("claude-haiku-5-5", request)


def _read(call_id: str, result: str) -> list[dict]:
    call = {"id": call_id, "function": {"name": "read_file", "arguments": '{"path": "notes.md"}'}}
    return [
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call_id, "content": result},
    ]


def _without_markers(messages: list[dict]) -> list[dict]:
    """*messages* as the cache compares them: a marker says where an entry ends, and is not part of the text."""
    plain = []
    for message in messages:
        content = message["content"]
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        plain.append(
            {"role": message["role"], "content": [{k: v for k, v in b.items() if k != "cache_control"} for b in blocks]}
        )
    return plain


async def test_a_tool_call_marks_the_system_prompt_and_the_conversation_for_caching() -> None:
    provider, sent = _provider()

    await _step(provider, [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": "17 x 23?"}])

    request = sent.sent[0]
    assert request["cache_control"] == {"type": "ephemeral"}, "the conversation: 5 minutes"
    # The tools and system prompt every task shares: an hour, before the shorter entry as the API requires.
    assert request["system"] == [{"type": "text", "text": _SYSTEM, "cache_control": {"type": "ephemeral", "ttl": "1h"}}]


async def test_the_next_step_starts_with_the_previous_steps_prompt() -> None:
    provider, sent = _provider()
    history: list[dict] = [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": "read notes.md"}]
    await _step(provider, history)
    history += [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "function": {"name": "read_file", "arguments": '{"path": "notes.md"}'}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "buy milk"},
    ]

    await _step(provider, history)

    first, second = sent.sent
    assert second["tools"] == first["tools"]
    assert second["system"] == first["system"]
    assert second["messages"][: len(first["messages"])] == first["messages"]


async def test_the_cached_conversation_ends_before_text_that_is_new_on_every_call() -> None:
    """A page view is sent last and changes with each call; an entry that holds it is never read again.

    The entry ended after the view, so every call that brought a new view read only the tools and system
    prompt from the cache: 12 to 25% of its input, where 97 to 99% was usual (2026-11-24 to 12-02).
    """
    provider, sent = _provider()
    history = [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": "open the page"}]
    history += _read("c1", "opened")

    await _step(provider, [*history, {"role": "user", "content": "view A"}], uncached_tail=1)
    history += _read("c2", "clicked")
    await _step(provider, [*history, {"role": "user", "content": "view B"}], uncached_tail=1)

    first, second = sent.sent
    assert "cache_control" not in first, "the top-level marker ends the entry at the last message: the view"
    assert first["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    result, view = first["messages"][-2:]
    assert result["content"][-1] == {
        "type": "tool_result",
        "tool_use_id": "c1",
        "content": "opened",
        "cache_control": {"type": "ephemeral"},
    }
    assert view == {"role": "user", "content": "view A"}
    # What the first call cached is the exact start of the second call, which marks only its own end.
    cached = _without_markers(first["messages"][:-1])
    assert _without_markers(second["messages"])[: len(cached)] == cached
    marked = [b for m in second["messages"] for b in m["content"] if isinstance(b, dict) and "cache_control" in b]
    assert [block["tool_use_id"] for block in marked] == ["c2"]


def test_the_marker_goes_on_the_last_block_that_can_hold_one_and_changes_no_kept_turn() -> None:
    from inference.providers.anthropic_provider import _conversation_cache

    thinking = {"type": "thinking", "thinking": "look first", "signature": "s"}
    kept_turn = [{"type": "tool_use", "id": "c1", "name": "read_file", "input": {}}, thinking]
    messages = [
        {"role": "user", "content": "open the page"},
        {"role": "assistant", "content": kept_turn},
        {"role": "user", "content": "view A"},
    ]

    assert _conversation_cache(messages, 1) == {}

    assert messages[1]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in messages[1]["content"][1], "a thinking block cannot hold a marker"
    assert kept_turn == [{"type": "tool_use", "id": "c1", "name": "read_file", "input": {}}, thinking], (
        "north sends a kept turn again as Claude wrote it"
    )

    text_only = [{"role": "user", "content": "open the page"}, {"role": "user", "content": "view A"}]
    _conversation_cache(text_only, 1)
    assert text_only[0]["content"] == [
        {"type": "text", "text": "open the page", "cache_control": {"type": "ephemeral"}}
    ]
    assert _conversation_cache(text_only, 0) == {"cache_control": {"type": "ephemeral"}}
