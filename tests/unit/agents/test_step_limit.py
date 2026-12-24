"""A run that used all its steps says what it finished and what is left.

It ended with one line, "Reached the maximum number of reasoning steps without a final answer.", so the
work of a long run was lost to the person who asked for it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agents.agentic_llm_agent import _NORTH_NOTE
from agents.models import AgentConfig, AgentDependencies, AgentPayload, AgentResult
from agents.step_limit import NOT_RUN, WRITE_SUMMARY
from inference.exceptions import AllModelsRateLimitedError
from inference.models import ToolCall, ToolCallResponse
from memory import SQLiteContextStore
from orchestrator.agent_runs import AgentRunStore
from tests.conftest import MockInferenceRouter
from tools.base import Tool
from tools.confidence import ConfidenceTracker
from tools.models import ToolInput, ToolOutput
from tools.registry import ToolRegistry

AGENTS_DIR = Path(__file__).parents[3] / "agents"
STEPS = 3


class _SavePage(Tool):
    name = "save_page"
    description = "Save the next page."
    parameters_schema = {"type": "object", "properties": {}}

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    async def run(self, input: ToolInput) -> ToolOutput:
        self.calls += 1
        return ToolOutput(success=True, data={"saved": f"page {self.calls}"})


class _Working(MockInferenceRouter):
    """Saves a page on every step. Asked for the summary, it gives *last* in order: a text, an error, or None
    for one more tool call."""

    def __init__(self, *last: str | Exception | None, answer_at: int = 0) -> None:
        self.requests: list = []
        self.asked: list = []
        self.last = list(last)
        self.answer_at = answer_at

    async def complete_with_tools(self, request, token_callback=None):
        self.requests.append(request)
        reply: str | Exception | None = "All done." if len(self.requests) == self.answer_at else None
        if any(WRITE_SUMMARY in str(message.get("content")) for message in request.messages):
            self.asked.append([dict(message) for message in request.messages])
            reply = self.last.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if reply is not None:
            return ToolCallResponse(type="message", content=reply, calls=[], model_used="mock", cost_usd=0.01)
        call = ToolCall(name="save_page", call_id=f"c{len(self.requests)}", params={})
        return ToolCallResponse(type="tool_calls", calls=[call], model_used="mock", cost_usd=0.01)


async def _run(tmp_path: Path, router: _Working, runs: AgentRunStore | None = None) -> tuple[AgentResult, _SavePage]:
    from agents.north.agent import NorthAgent

    tool = _SavePage()
    deps = AgentDependencies(
        context_store=SQLiteContextStore(tmp_path / "memory.db"),
        inference_router=router,
        tool_registry=ToolRegistry(auto_register=False),
        confidence_tracker=ConfidenceTracker(db_path=tmp_path / "tools.db"),
        agent_max_iterations=STEPS,
        agent_run_store=runs,
    )
    deps.tool_registry.register(tool)
    agent = NorthAgent(AgentConfig.from_yaml(AGENTS_DIR / "north" / "config.yaml"), deps)
    return await agent.run(AgentPayload(task_id="long", run_id="r1", prompt="save the five pages")), tool


async def test_it_says_what_is_finished_and_what_is_left(tmp_path: Path) -> None:
    router = _Working("Saved 3 of 5 pages. Pages 4 and 5 are left.")

    result, tool = await _run(tmp_path, router)

    assert result.output.startswith("**North stopped at its limit of 3 steps, before this was finished.**")
    assert "Pages 4 and 5 are left." in result.output
    assert result.data["outcome_status"] == "blocked" and result.data["at_step_limit"] is True
    assert (tool.calls, len(router.requests)) == (STEPS, STEPS + 1)
    assert result.cost_usd == pytest.approx(0.04)  # the summary is counted too


async def test_the_summary_is_asked_for_by_north_with_the_whole_run_in_view(tmp_path: Path) -> None:
    router = _Working("Saved 3 pages.")

    await _run(tmp_path, router)

    assert router.asked[0][-1] == {"role": "user", "content": _NORTH_NOTE + WRITE_SUMMARY}
    assert "page 3" in str(router.asked[0])  # the last step's result is there
    # The same tools as before: a provider can refuse tool calls in a conversation that offers none.
    assert router.requests[-1].tools == router.requests[-2].tools


async def test_an_answer_on_the_very_last_step_is_an_ordinary_answer(tmp_path: Path) -> None:
    result, _ = await _run(tmp_path, _Working(answer_at=STEPS))

    assert result.output == "All done."
    assert result.data["outcome_status"] == "response_ready" and result.data["at_step_limit"] is False


async def test_a_tool_it_asks_for_instead_does_not_run(tmp_path: Path) -> None:
    router = _Working(None, "Saved 3 pages.")

    result, tool = await _run(tmp_path, router)

    assert tool.calls == STEPS
    assert router.asked[1][-1]["content"] == NOT_RUN
    assert result.output.endswith("Saved 3 pages.")


@pytest.mark.parametrize("last", [(None, None), ("",), (RuntimeError("bad reply"),)], ids=["tools", "empty", "error"])
async def test_with_no_summary_it_lists_the_tools_that_worked(tmp_path: Path, last: tuple) -> None:
    result, _ = await _run(tmp_path, _Working(*last))

    assert "limit of 3 steps" in result.output
    assert "save_page (3)" in result.output


async def test_with_no_model_left_it_waits_and_then_only_writes_the_summary(tmp_path: Path) -> None:
    """The run is paused like at any other step, and continuing it repeats none of the work."""
    runs = AgentRunStore(tmp_path / "runs.db")
    with pytest.raises(AllModelsRateLimitedError):
        await _run(tmp_path, _Working(AllModelsRateLimitedError("no credit")), runs)

    router = _Working("Saved 3 pages.")
    result, tool = await _run(tmp_path, router, runs)

    assert (tool.calls, len(router.requests)) == (0, 1)
    assert result.output.endswith("Saved 3 pages.")
