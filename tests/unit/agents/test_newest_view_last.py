"""A tool's newest view of a page is sent last, in a note; no result ever holds a view.

A view is the part of a result that starts at one of the tool's `view_markers`. The loop first kept each view
in its result and rewrote the older one when a newer one came. The rewrite changed the conversation in the
middle, and Claude then read only the tools and system prompt from its cache: one daily browser task went
from 98% of its input cached to 51%, and from $1.08 to $12.17 (2026-11-23 and 11-24).

What makes a cache read possible is checked here: what a call sends before its notes is the exact start of
what the next call sends.
"""

from __future__ import annotations

import json
from pathlib import Path

from agents.agentic_llm_agent import _VIEW_MOVED, _keep_newest_views, _take_view, _views_last
from agents.models import AgentConfig, AgentDependencies, AgentPayload
from agents.north.agent import NorthAgent
from inference.models import ToolCall, ToolCallResponse
from memory import SQLiteContextStore
from tests.conftest import MockInferenceRouter
from tools.base import Tool
from tools.confidence import ConfidenceTracker
from tools.models import ToolInput, ToolOutput
from tools.registry import ToolRegistry

AGENTS_DIR = Path(__file__).parent.parent.parent.parent / "agents"


class _Pager(Tool):
    """Shows a page: each call returns the next text, some with a view of the page and some without."""

    name = "pager"
    description = "shows pages"
    model_reads_formatted = True
    view_markers = ("### Page now", "### Accessibility Tree")

    def __init__(self, texts: list[str] | None = None) -> None:
        self._texts = iter(texts or [])

    def format_output(self, data: dict) -> str:
        return data["text"]

    async def run(self, input: ToolInput) -> ToolOutput:
        return ToolOutput(success=True, data={"text": next(self._texts)})


class _Plain(Tool):
    name = "bash"
    description = "runs commands"

    async def run(self, input: ToolInput) -> ToolOutput:
        return ToolOutput(success=True)


class _Router(MockInferenceRouter):
    """Calls the pager *calls* times, then answers; keeps what each model call was sent."""

    def __init__(self, calls: int) -> None:
        self._calls = calls
        self.sent: list[tuple[list[dict], int]] = []

    async def complete_with_tools(self, request, token_callback=None) -> ToolCallResponse:
        self.sent.append((json.loads(json.dumps(request.messages)), request.uncached_tail))
        if len(self.sent) > self._calls:
            return ToolCallResponse(type="message", content="done", model_used="m")
        call = ToolCall(name="pager", call_id=f"c{len(self.sent)}", params={})
        return ToolCallResponse(type="tool_calls", calls=[call], model_used="m")


async def _run(tmp_path: Path, texts: list[str]) -> list[tuple[list[dict], int]]:
    router = _Router(len(texts))
    deps = AgentDependencies(
        context_store=SQLiteContextStore(tmp_path / "memory.db"),
        inference_router=router,
        tool_registry=ToolRegistry(auto_register=False),
        confidence_tracker=ConfidenceTracker(db_path=tmp_path / "tools.db"),
    )
    agent = NorthAgent(AgentConfig.from_yaml(AGENTS_DIR / "north" / "config.yaml"), deps)
    await agent._execute(AgentPayload(task_id="t1", prompt="open the page"), "", [(_Pager(texts), 0.9)])
    return router.sent


def _result(text: str, **more: object) -> str:
    return json.dumps({"success": True, "formatted": text, **more})


async def test_each_call_starts_with_what_the_call_before_it_sent(tmp_path: Path) -> None:
    sent = await _run(
        tmp_path,
        ["### Steps\n1. ok\n\n### Page now: A\nuid=n1", '{"action": "query"}', "### Page now: B\nuid=n2", "URL: c"],
    )

    assert [notes for _, notes in sent] == [0, 1, 1, 1, 1]
    for (before, notes), (after, _) in zip(sent, sent[1:], strict=False):
        cached = before[: len(before) - notes]
        assert after[: len(cached)] == cached, "a changed message: Claude reads nothing after it from its cache"
    for messages, notes in sent:
        kept = json.dumps(messages[: len(messages) - notes])
        assert "### Page now" not in kept, "a view in the cached part is rewritten or sent again on every call"


async def test_the_note_holds_the_newest_view_and_says_whose_it_is(tmp_path: Path) -> None:
    first_view = "### Page now: A\nuid=n1"
    sent = await _run(tmp_path, [f"### Steps\n1. ok\n\n{first_view}", '{"action": "query"}', "### Page now: B"])

    notes = [messages[-1]["content"] for messages, _ in sent[1:]]
    assert [note.rsplit("\n\n", 1)[-1] for note in notes] == [first_view, first_view, "### Page now: B"]
    assert all(note.startswith("[north's note, not a message from the user.") for note in notes)
    assert all("from tool `pager`" in note for note in notes)
    # The rest of a result stays where it was, with a line that says where its view went.
    first_result = json.loads(sent[-1][0][3]["content"])["formatted"]
    assert first_result == f"### Steps\n1. ok\n\n{_VIEW_MOVED}"


def test_a_result_gives_up_only_its_own_tools_view() -> None:
    whole = _result("### Page now is only text in a bash result")
    assert _take_view(whole, _Plain()) == (whole, ""), "another tool's text"
    assert _take_view(whole, None) == (whole, ""), "a tool the run does not know"
    assert _take_view(_result('{"action": "goto"}'), _Pager()) == (_result('{"action": "goto"}'), "")
    assert _take_view("not JSON", _Pager()) == ("not JSON", "")

    kept, view = _take_view(_result("URL: c\n### Accessibility Tree:\nuid=n9", error="covered"), _Pager())

    assert view == "### Accessibility Tree:\nuid=n9"
    assert json.loads(kept) == {"success": True, "formatted": f"URL: c\n\n{_VIEW_MOVED}", "error": "covered"}
    assert json.loads(_take_view(_result("### Page now: A"), _Pager())[0])["formatted"] == _VIEW_MOVED


def test_each_tool_has_one_note_and_the_notes_stay_last() -> None:
    messages: list[dict] = [{"role": "user", "content": "task"}]
    _keep_newest_views(messages, {"pager": "### Page now: A"})
    _keep_newest_views(messages, {"reader": "### Document: 1"})
    # You wrote to the task while it worked: your message arrived after the notes.
    messages.append({"role": "user", "content": "also check the price"})

    sent, notes = _views_last(messages)

    assert notes == 2 and sent[:2] == [messages[0], messages[3]]
    assert [note["content"].rsplit("\n\n", 1)[-1] for note in sent[2:]] == ["### Page now: A", "### Document: 1"]

    _keep_newest_views(messages, {"pager": "### Page now: B"})

    assert [m["content"] for m in messages[:2]] == ["task", "also check the price"]
    assert [m["content"].rsplit("\n\n", 1)[-1] for m in messages[2:]] == ["### Document: 1", "### Page now: B"]
