"""A call that keeps giving the same result is noted at 3 and stops the run at 6.

In the 2026-12-08 LinkedIn run one checkbox call came back the same about 60 times, and on 2026-12-03 a
run repeated calls 148 times until the iteration limit. Nothing in the loop counted them.
"""

from __future__ import annotations

import json
from pathlib import Path

from agents.models import AgentConfig, AgentDependencies, AgentPayload
from agents.repeated_calls import NOTE_AT, STOP_AT, RepeatedCalls, with_repeat_note
from inference.models import ToolCall, ToolCallResponse
from memory import SQLiteContextStore
from tests.conftest import MockInferenceRouter
from tools.base import Tool
from tools.confidence import ConfidenceTracker
from tools.models import ToolInput, ToolOutput
from tools.registry import ToolRegistry

AGENTS_DIR = Path(__file__).parents[3] / "agents"


def test_only_the_same_call_with_the_same_result_is_a_repeat() -> None:
    repeats = RepeatedCalls()
    assert [repeats.count("browser", {"uid": "n54"}, "ok") for _ in range(3)] == [1, 2, 3]
    assert repeats.count("browser", {"uid": "n55"}, "ok") == 1  # other params
    assert repeats.count("browser", {"uid": "n54"}, "changed") == 1  # a poll that sees a change
    assert repeats.count("ask_user", {"question": "q"}, "yes") == 0  # asking again is not counted


def test_the_first_call_that_reaches_the_limit_is_named() -> None:
    repeats = RepeatedCalls()
    for _ in range(STOP_AT - 1):
        repeats.count("browser", {"action": "check", "uid": "n54", "selector": ""}, "ok")
    assert repeats.stuck == ""
    repeats.count("browser", {"action": "check", "uid": "n54", "selector": ""}, "ok")
    assert repeats.stuck == 'browser {"action": "check", "uid": "n54"}'


def test_the_note_goes_inside_a_json_result_and_after_a_text_one() -> None:
    noted = json.loads(with_repeat_note(json.dumps({"success": True}), 3, "[north] "))
    assert noted["success"] is True
    assert noted["north_note"].startswith("[north] This exact call has given this exact result 3 times")
    assert with_repeat_note("plain", 4, "[north] ").startswith("plain\n\n[north] This exact call")


class _Same(Tool):
    name = "press_button"
    description = "Press the button."
    parameters_schema = {"type": "object", "properties": {}}

    def __init__(self, changing: bool = False) -> None:
        super().__init__()
        self.calls = 0
        self.changing = changing

    async def run(self, input: ToolInput) -> ToolOutput:
        self.calls += 1
        return ToolOutput(success=True, data={"state": self.calls if self.changing else "unchanged"})


class _Pressing(MockInferenceRouter):
    """A model that presses the same button on every turn, and answers after *answer_after* turns."""

    def __init__(self, answer_after: int) -> None:
        self.requests = []
        self.answer_after = answer_after

    async def complete_with_tools(self, request, token_callback=None):
        self.requests.append(request)
        if len(self.requests) > self.answer_after:
            return ToolCallResponse(type="message", content="done", calls=[], model_used="mock")
        call = ToolCall(name="press_button", call_id=f"c{len(self.requests)}", params={})
        return ToolCallResponse(type="tool_calls", calls=[call], model_used="mock")


def _agent(tmp_path: Path, router: MockInferenceRouter, tool: Tool):
    from agents.north.agent import NorthAgent

    deps = AgentDependencies(
        context_store=SQLiteContextStore(tmp_path / "memory.db"),
        inference_router=router,
        tool_registry=ToolRegistry(auto_register=False),
        confidence_tracker=ConfidenceTracker(db_path=tmp_path / "tools.db"),
        agent_max_iterations=40,
    )
    deps.tool_registry.register(tool)
    return NorthAgent(AgentConfig.from_yaml(AGENTS_DIR / "north" / "config.yaml"), deps)


def _last_result(request) -> str:
    return [message for message in request.messages if message.get("role") == "tool"][-1]["content"]


async def test_a_run_that_repeats_one_call_is_told_then_stopped(tmp_path: Path) -> None:
    router, tool = _Pressing(answer_after=40), _Same()
    agent = _agent(tmp_path, router, tool)

    result = await agent.run(AgentPayload(task_id="stuck", prompt="press it"))

    assert tool.calls == STOP_AT
    assert result.data["outcome_status"] == "blocked"
    assert "gave the same result 6 times" in result.output
    assert "north_note" not in _last_result(router.requests[NOTE_AT - 1])  # the 2nd result, read by turn 3
    assert "this exact result 3 times" in _last_result(router.requests[NOTE_AT])


async def test_a_call_whose_result_changes_is_not_stopped(tmp_path: Path) -> None:
    router, tool = _Pressing(answer_after=STOP_AT + 2), _Same(changing=True)
    agent = _agent(tmp_path, router, tool)

    result = await agent.run(AgentPayload(task_id="polling", prompt="press it"))

    assert result.output == "done"
    assert tool.calls == STOP_AT + 2
