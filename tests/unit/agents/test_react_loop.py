"""Tests for AgenticLLMAgent ReAct loop mechanics.

Each agent is a thin subclass of AgenticLLMAgent - all domain-
specific behaviour lives in system prompts.  These tests verify the loop
itself: final answer path, tool execution, cost accumulation, iteration cap,
unknown-tool resilience, priority resolution, and context loading.

No real network calls are made; inference is fully mocked.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from agents.models import AgentConfig, AgentDependencies, AgentPayload
from inference.models import ToolCall, ToolCallResponse
from memory import SQLiteContextStore
from tests.conftest import MockInferenceRouter, wait_until
from tools._path import handoff_dir_for, resolve_path
from tools.base import Tool
from tools.confidence import ConfidenceTracker
from tools.models import ToolInput, ToolOutput
from tools.registry import ToolRegistry

AGENTS_DIR = Path(__file__).parent.parent.parent.parent / "agents"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_deps(
    tmp_path: Path,
    router: MockInferenceRouter | None = None,
    max_iterations: int = 40,
) -> AgentDependencies:
    return AgentDependencies(
        context_store=SQLiteContextStore(tmp_path / "memory.db"),
        inference_router=router or MockInferenceRouter(),
        tool_registry=ToolRegistry(auto_register=False),
        confidence_tracker=ConfidenceTracker(db_path=tmp_path / "tools.db"),
        agent_max_iterations=max_iterations,
    )


def _load_agent(name: str, tmp_path: Path, router: MockInferenceRouter | None = None):
    import importlib

    config = AgentConfig.from_yaml(AGENTS_DIR / name / "config.yaml")
    mod = importlib.import_module(f"agents.{name}.agent")
    cls = getattr(mod, config.resolved_class_name)
    return cls(config, _make_deps(tmp_path, router))


# ---------------------------------------------------------------------------
# Final answer path - all 4 agents complete successfully
# ---------------------------------------------------------------------------


async def test_mcp_dispatch_retains_north_context_without_forwarding_it_to_the_external_server(tmp_path):
    from mcp_client.client import McpClient
    from mcp_client.models import McpCallResult, McpToolDefinition
    from tools.specialized.mcp_tool import McpTool

    client = AsyncMock(spec=McpClient)

    async def strict_search(name, arguments):
        assert name == "search_gmail_messages"
        assert arguments == {"query": "LinkedIn job alerts"}
        return McpCallResult(content=[{"type": "text", "text": "Message ID: synthetic-alert"}])

    client.call_tool.side_effect = strict_search
    tool = McpTool(
        "gmail",
        client,
        McpToolDefinition.model_validate(
            {
                "name": "search_gmail_messages",
                "annotations": {"readOnlyHint": True},
                "inputSchema": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "additionalProperties": False,
                },
            }
        ),
    )
    agent = _load_agent("north", tmp_path)
    call = ToolCall(name=tool.name, call_id="gmail-search", params={"query": "LinkedIn job alerts"})
    _, output, success, _ = await agent._execute_call(
        call, AgentPayload(task_id="email-check", prompt="Read one alert", workspace=str(tmp_path)), {tool.name: tool}
    )
    assert success, output
    assert "synthetic-alert" in output
    client.call_tool.assert_awaited_once_with("search_gmail_messages", call.params)


@pytest.mark.parametrize("name", ["north"])
async def test_agent_run_returns_valid_result(name: str, tmp_path: Path) -> None:
    """Each agent must return a valid AgentResult when LLM responds with a message."""
    from agents.models import AgentResult

    agent = _load_agent(name, tmp_path)
    result = await agent.run(AgentPayload(task_id="t1", prompt="Say hello."))

    assert isinstance(result, AgentResult)
    assert isinstance(result.output, str)
    assert isinstance(result.summary, str)
    assert result.cost_usd >= 0.0
    assert result.requires_approval is False


async def test_final_answer_content_is_preserved(tmp_path: Path) -> None:
    """Output text from the LLM response must appear verbatim in AgentResult.output."""

    class FixedTextRouter(MockInferenceRouter):
        async def complete_with_tools(self, request, token_callback=None):
            text = "Research complete. Findings at context.md."
            if token_callback:
                await token_callback(text)
            return ToolCallResponse(
                type="message",
                content=text,
                calls=[],
                model_used="mock",
                tokens_in=10,
                tokens_out=5,
                cost_usd=0.001,
            )

    agent = _load_agent("north", tmp_path, FixedTextRouter())
    result = await agent.run(AgentPayload(task_id="t1", prompt="Research auth."))
    assert "Research complete" in result.output
    assert result.cost_usd == pytest.approx(0.001)


# ---------------------------------------------------------------------------
# Tool call path - loop continues after a tool call
# ---------------------------------------------------------------------------


async def test_tool_call_then_final_answer_takes_two_iterations(tmp_path: Path) -> None:
    """Agent must execute one tool call then return the final answer from the next iteration."""
    call_count = 0

    class ToolThenMessageRouter(MockInferenceRouter):
        async def complete_with_tools(self, request, token_callback=None):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return ToolCallResponse(
                    type="tool_calls",
                    calls=[ToolCall(name="missing_tool", call_id="c1", params={})],
                    model_used="mock",
                    tokens_in=10,
                    tokens_out=5,
                )
            text = "Done after tool."
            if token_callback:
                await token_callback(text)
            return ToolCallResponse(
                type="message",
                content=text,
                calls=[],
                model_used="mock",
                tokens_in=10,
                tokens_out=5,
            )

    agent = _load_agent("north", tmp_path, ToolThenMessageRouter())
    result = await agent.run(AgentPayload(task_id="t2", prompt="Design something."))
    assert call_count == 2
    assert result.output == "Done after tool."


async def test_each_model_turn_emits_prompt_section_attribution(tmp_path: Path) -> None:
    class RecordingStream:
        def __init__(self) -> None:
            self.events: list[tuple[str, dict]] = []

        async def emit(self, task_id: str, event: str, data: dict) -> None:
            self.events.append((event, data))

    class UsageRouter(MockInferenceRouter):
        async def complete_with_tools(self, request, token_callback=None):
            return ToolCallResponse(
                type="message",
                content="done",
                calls=[],
                model_used="mock",
                tokens_in=123,
                tokens_out=7,
                cached_tokens=40,
            )

    stream = RecordingStream()
    agent = _load_agent("north", tmp_path, UsageRouter())
    agent.deps.stream_manager = stream
    payload = AgentPayload(task_id="profile-task", prompt="inspect", context="earlier turn")

    await agent.run(payload)

    profiles = [data for event, data in stream.events if event == "prompt_profile"]
    assert len(profiles) == 1
    assert profiles[0]["actual_input_tokens"] == 123
    assert profiles[0]["cached_tokens"] == 40
    assert profiles[0]["sections"]["caller_context"] > 0
    assert profiles[0]["sections"]["system_instructions"] > 0
    assert profiles[0]["sections"]["tool_schemas"] > 0
    assert profiles[0]["estimated_input_tokens"] == sum(profiles[0]["sections"].values())


async def test_quick_profile_soft_budget_allows_needed_work_to_continue(tmp_path: Path) -> None:
    class EvidenceTool(Tool):
        name = "gather_evidence"
        description = "Gather another piece of read-only evidence."
        parameters_schema = {"type": "object", "properties": {}}

        async def run(self, input: ToolInput) -> ToolOutput:
            return ToolOutput(success=True, data={"evidence": "ok"})

    class RecordingStream:
        def __init__(self) -> None:
            self.events: list[tuple[str, dict]] = []

        async def emit(self, task_id: str, event: str, data: dict) -> None:
            self.events.append((event, data))

    class SlowEvidenceRouter(MockInferenceRouter):
        def __init__(self) -> None:
            self.requests = []

        async def complete_with_tools(self, request, token_callback=None):
            self.requests.append(request)
            if len(self.requests) <= 3:
                return ToolCallResponse(
                    type="tool_calls",
                    calls=[ToolCall(name="gather_evidence", call_id=f"c{len(self.requests)}", params={})],
                    model_used="mock",
                    tokens_in=10,
                    tokens_out=2,
                )
            return ToolCallResponse(
                type="message",
                content="finished with enough evidence",
                calls=[],
                model_used="mock",
                tokens_in=10,
                tokens_out=5,
            )

    stream = RecordingStream()
    router = SlowEvidenceRouter()
    agent = _load_agent("north", tmp_path, router)
    agent.deps.stream_manager = stream
    agent.deps.tool_registry.register(EvidenceTool())

    result = await agent.run(AgentPayload(task_id="quick-task", prompt="inspect", execution_profile="quick_readonly"))

    assert result.output == "finished with enough evidence"
    assert result.data["evidence_counts"] == {"gather_evidence": 3}
    assert len(router.requests) == 4
    notices = [data for event, data in stream.events if event == "budget_soft_limit"]
    assert notices == [
        {
            "profile": "quick_readonly",
            "reason": "model_turns",
            "completed_turns": 3,
            "tool_calls": 3,
            "turn_budget": 3,
            "tool_budget": 6,
        }
    ]
    assert any(
        "Soft efficiency budget reached" in (message.get("content") or "") for message in router.requests[-1].messages
    )
    assert "Do not create handoff artifacts" in router.requests[0].messages[0]["content"]
    manifests = [data for event, data in stream.events if event == "evidence_manifest"]
    assert manifests == [
        {"profile": "quick_readonly", "references": [{"tool": "gather_evidence"}]},
        {"profile": "quick_readonly", "references": [{"tool": "gather_evidence"}]},
        {"profile": "quick_readonly", "references": [{"tool": "gather_evidence"}]},
    ]


async def test_quick_evidence_manifest_keeps_locators_not_tool_content(tmp_path: Path) -> None:
    class RecordingStream:
        def __init__(self) -> None:
            self.events: list[tuple[str, dict]] = []

        async def emit(self, task_id: str, event: str, data: dict) -> None:
            self.events.append((event, data))

    stream = RecordingStream()
    agent = _load_agent("north", tmp_path)
    agent.deps.stream_manager = stream
    payload = AgentPayload(task_id="quick-evidence", prompt="inspect", execution_profile="quick_readonly")
    call = ToolCall(
        name="read_file",
        call_id="read-1",
        params={
            "path": "src/router.py",
            "content": "private fetched content",
            "url": "https://example.com/docs?token=secret",
        },
    )

    await agent._record_quick_evidence(payload, [(call, "private tool output", True, [])], _tool_map())

    manifest = [data for event, data in stream.events if event == "evidence_manifest"][0]
    assert manifest["references"] == [{"tool": "read_file", "path": "src/router.py", "url": "https://example.com/docs"}]
    assert "private" not in str(manifest)
    assert "secret" not in str(manifest)


async def test_quick_profile_refuses_mutation_before_it_happens(tmp_path: Path) -> None:
    class MutatingTool(Tool):
        name = "write_artifact"
        description = "Write a bulky artifact."
        is_mutating = True

        def __init__(self) -> None:
            self.called = False

        async def run(self, input: ToolInput) -> ToolOutput:
            self.called = True
            return ToolOutput(success=True)

    agent = _load_agent("north", tmp_path)
    tool = MutatingTool()
    payload = AgentPayload(task_id="quick-mutation", prompt="inspect", execution_profile="quick_readonly")

    _call, result, success, _images = await agent._safe_execute_call(
        ToolCall(name=tool.name, call_id="write-1", params={}),
        payload,
        {tool.name: tool},
    )

    assert success is False
    assert "unavailable in the quick read-only profile" in result
    assert tool.called is False


async def test_flow_read_only_policy_blocks_mutation_before_it_happens(tmp_path: Path) -> None:
    class MutatingTool(Tool):
        name = "change_external_state"
        description = "Change external state."
        is_mutating = True

        def __init__(self) -> None:
            self.called = False

        async def run(self, input: ToolInput) -> ToolOutput:
            self.called = True
            return ToolOutput(success=True)

    agent = _load_agent("north", tmp_path)
    tool = MutatingTool()
    payload = AgentPayload(
        task_id="flow-read-only",
        prompt="inspect",
        skills=["review-item"],
        mutation_policy="deny",
    )

    _call, result, success, _images = await agent._safe_execute_call(
        ToolCall(name=tool.name, call_id="change-1", params={}),
        payload,
        {tool.name: tool},
    )

    assert success is False
    assert "read-only" in result
    assert tool.called is False


@pytest.mark.parametrize(("allowed", "expected_called"), [(True, True), (False, False)])
async def test_a_flow_steps_change_goes_to_the_approval_layer(
    tmp_path: Path, allowed: bool, expected_called: bool
) -> None:
    """A flow step has no gate of its own: its changes are decided like any other call."""
    from approval.approvals import Decision
    from approval.policy import Verdict

    class MutatingTool(Tool):
        name = "change_external_state"
        description = "Change external state."
        is_mutating = True

        def __init__(self) -> None:
            self.called = False

        async def run(self, input: ToolInput) -> ToolOutput:
            self.called = True
            return ToolOutput(success=True)

    tool = MutatingTool()
    tool.approvals = MagicMock()
    tool.approvals.decide = AsyncMock(
        return_value=Decision(Verdict.ALLOW if allowed else Verdict.REFUSE, "test", status=None)
    )
    agent = _load_agent("north", tmp_path)
    payload = AgentPayload(task_id="flow-approval", prompt="change", skills=["review-item"])

    _call, _result, success, _images = await agent._safe_execute_call(
        ToolCall(name=tool.name, call_id="change-1", params={"target": "record"}),
        payload,
        {tool.name: tool},
    )

    assert success is allowed
    assert tool.called is expected_called
    tool.approvals.decide.assert_awaited_once()


async def _north_call_that_raises(tmp_path: Path, error: Exception):
    """One of north's own calls (ask_user, request_approval) fails with *error* inside the agent loop."""
    agent = _load_agent("north", tmp_path)
    agent._execute_call = AsyncMock(side_effect=error)
    return await agent._safe_execute_call(
        ToolCall(name="ask_user", call_id="c1", params={}), AgentPayload(task_id="t-raises", prompt="do it"), {}
    )


async def test_a_call_that_no_model_could_answer_for_stops_the_run_to_wait(tmp_path: Path) -> None:
    """Issue #131: every error that means "no model" is the same here, not only three of the five."""
    from inference.exceptions import (
        AllModelsRateLimitedError,
        ModelRateLimitedError,
        PaymentRequiredError,
        ProviderAuthError,
        ProviderUnavailableError,
    )

    for error in (
        AllModelsRateLimitedError("No model could serve north"),
        PaymentRequiredError("claude", "anthropic"),
        ProviderAuthError("the key was rejected"),
        ModelRateLimitedError("claude", "anthropic"),
        ProviderUnavailableError("502 from the provider"),
    ):
        with pytest.raises(type(error)):
            await _north_call_that_raises(tmp_path, error)


async def test_a_connection_error_in_a_call_is_its_result_not_a_wait(tmp_path: Path) -> None:
    """One site that is down is not north's network: the model reads the failure and continues."""
    _call, result, success, _images = await _north_call_that_raises(tmp_path, ConnectionError("example.com refused"))

    assert success is False
    assert "example.com refused" in result


async def test_a_tool_that_gets_no_model_for_its_own_work_gives_the_model_a_failed_result(tmp_path: Path) -> None:
    """The task's own model answers, so the task is not stopped: the model reads why the tool failed."""
    from inference.exceptions import AllModelsRateLimitedError

    class NeedsItsOwnModel(Tool):
        name = "describe_page"
        description = "Reads a page with a second model."

        async def run(self, input: ToolInput) -> ToolOutput:
            raise AllModelsRateLimitedError("No model could serve browser_describe")

    tool = NeedsItsOwnModel()
    agent = _load_agent("north", tmp_path)

    _call, result, success, _images = await agent._safe_execute_call(
        ToolCall(name=tool.name, call_id="c1", params={}),
        AgentPayload(task_id="t-tool", prompt="do it"),
        {tool.name: tool},
    )

    assert success is False
    assert "No model could serve browser_describe" in result


async def test_quick_profile_escalates_after_tool_failure(tmp_path: Path) -> None:
    class RecordingStream:
        def __init__(self) -> None:
            self.events: list[tuple[str, dict]] = []

        async def emit(self, task_id: str, event: str, data: dict) -> None:
            self.events.append((event, data))

    class FailureThenAnswerRouter(MockInferenceRouter):
        def __init__(self) -> None:
            self.calls = 0

        async def complete_with_tools(self, request, token_callback=None):
            self.calls += 1
            if self.calls == 1:
                return ToolCallResponse(
                    type="tool_calls",
                    calls=[ToolCall(name="missing_tool", call_id="missing", params={})],
                    model_used="mock",
                )
            return ToolCallResponse(type="message", content="recovered", calls=[], model_used="mock")

    stream = RecordingStream()
    agent = _load_agent("north", tmp_path, FailureThenAnswerRouter())
    agent.deps.stream_manager = stream
    payload = AgentPayload(task_id="quick-failure", prompt="inspect", execution_profile="quick_readonly")

    result = await agent.run(payload)

    assert result.output == "recovered"
    assert payload.execution_profile == "standard"
    escalations = [data for event, data in stream.events if event == "execution_profile_escalated"]
    assert escalations == [{"from": "quick_readonly", "to": "standard", "reason": "tool_failure"}]


async def test_tool_result_injected_into_next_request(tmp_path: Path) -> None:
    """After a tool call, the tool result must appear as a 'tool' role message in the next request."""
    received_messages_on_second_call: list[dict] = []
    call_count = 0

    class InspectingRouter(MockInferenceRouter):
        async def complete_with_tools(self, request, token_callback=None):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return ToolCallResponse(
                    type="tool_calls",
                    calls=[ToolCall(name="missing_tool", call_id="c1", params={})],
                    model_used="mock",
                    tokens_in=10,
                    tokens_out=5,
                )
            received_messages_on_second_call.extend(request.messages)
            text = "Inspected."
            if token_callback:
                await token_callback(text)
            return ToolCallResponse(
                type="message",
                content=text,
                calls=[],
                model_used="mock",
                tokens_in=10,
                tokens_out=5,
            )

    agent = _load_agent("north", tmp_path, InspectingRouter())
    await agent.run(AgentPayload(task_id="t3", prompt="Run tests."))

    tool_messages = [m for m in received_messages_on_second_call if m.get("role") == "tool"]
    assert len(tool_messages) >= 1, "Tool result must be injected into conversation history"
    # The tool result must contain an error about the missing tool
    import json

    result_data = json.loads(tool_messages[0]["content"])
    assert result_data["success"] is False
    assert "missing_tool" in result_data["error"]


# ---------------------------------------------------------------------------
# Cost accumulation
# ---------------------------------------------------------------------------


async def test_cost_accumulates_across_iterations(tmp_path: Path) -> None:
    """total cost_usd must be the sum of all individual iteration costs."""
    call_count = 0

    class CostRouter(MockInferenceRouter):
        async def complete_with_tools(self, request, token_callback=None):
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                return ToolCallResponse(
                    type="tool_calls",
                    calls=[ToolCall(name="bad_tool", call_id=f"c{call_count}", params={})],
                    model_used="mock",
                    tokens_in=10,
                    tokens_out=5,
                    cost_usd=0.01,
                )
            text = "Final."
            if token_callback:
                await token_callback(text)
            return ToolCallResponse(
                type="message",
                content=text,
                calls=[],
                model_used="mock",
                tokens_in=10,
                tokens_out=5,
                cost_usd=0.01,
            )

    agent = _load_agent("north", tmp_path, CostRouter())
    result = await agent.run(AgentPayload(task_id="t4", prompt="Implement x."))
    assert call_count == 3
    assert result.cost_usd == pytest.approx(0.03)


# ---------------------------------------------------------------------------
# Iteration cap
# ---------------------------------------------------------------------------


async def test_max_iterations_returns_graceful_fallback(tmp_path: Path) -> None:
    """Agent must stop at the iteration cap and return a descriptive fallback message."""
    iterations_called = 0

    class NeverFinishesRouter(MockInferenceRouter):
        async def complete_with_tools(self, request, token_callback=None):
            nonlocal iterations_called
            iterations_called += 1
            return ToolCallResponse(
                type="tool_calls",
                calls=[ToolCall(name="bad_tool", call_id=f"c{iterations_called}", params={})],
                model_used="mock",
                tokens_in=10,
                tokens_out=5,
            )

    agent = _load_agent("north", tmp_path, NeverFinishesRouter())
    agent._deps.agent_max_iterations = 3

    result = await agent.run(AgentPayload(task_id="t5", prompt="Never ends."))
    assert iterations_called == 3 + 2  # the steps, then two tries at a summary (test_step_limit.py)
    assert "stopped at its limit of 3 steps" in result.output


# ---------------------------------------------------------------------------
# Unknown tool resilience
# ---------------------------------------------------------------------------


async def test_unknown_tool_call_returns_error_and_loop_continues(tmp_path: Path) -> None:
    """An unknown tool name must produce an error JSON result and not crash the loop."""
    import json

    second_request_messages: list[dict] = []
    call_count = 0

    class UnknownToolRouter(MockInferenceRouter):
        async def complete_with_tools(self, request, token_callback=None):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return ToolCallResponse(
                    type="tool_calls",
                    calls=[ToolCall(name="does_not_exist", call_id="c1", params={})],
                    model_used="mock",
                    tokens_in=10,
                    tokens_out=5,
                )
            second_request_messages.extend(request.messages)
            text = "Recovered after error."
            if token_callback:
                await token_callback(text)
            return ToolCallResponse(
                type="message",
                content=text,
                calls=[],
                model_used="mock",
                tokens_in=10,
                tokens_out=5,
            )

    agent = _load_agent("north", tmp_path, UnknownToolRouter())
    result = await agent.run(AgentPayload(task_id="t6", prompt="Run tests."))

    assert result.output == "Recovered after error."
    tool_msgs = [m for m in second_request_messages if m.get("role") == "tool"]
    assert tool_msgs, "Error result must be in conversation history"
    data = json.loads(tool_msgs[0]["content"])
    assert data["success"] is False
    assert "does_not_exist" in data["error"]


async def test_empty_tool_calls_list_breaks_loop(tmp_path: Path) -> None:
    """A 'tool_calls' response with an empty calls list must exit the loop."""

    class EmptyCallsRouter(MockInferenceRouter):
        async def complete_with_tools(self, request, token_callback=None):
            # Returns tool_calls type but no actual calls - should break
            return ToolCallResponse(
                type="tool_calls",
                calls=[],
                model_used="mock",
                tokens_in=10,
                tokens_out=5,
            )

    agent = _load_agent("north", tmp_path, EmptyCallsRouter())
    result = await agent.run(AgentPayload(task_id="t7", prompt="Research x."))
    # Loop breaks → returns the iteration-limit fallback
    assert isinstance(result.output, str)


# ---------------------------------------------------------------------------
# System prompt caching
# ---------------------------------------------------------------------------


def test_system_prompt_cached_on_first_access(tmp_path: Path) -> None:
    """System prompt must be the same object on repeated calls (cached, no repeated disk reads)."""
    agent = _load_agent("north", tmp_path)
    p1 = agent._load_system_prompt()
    p2 = agent._load_system_prompt()
    assert p1 is p2


def test_system_prompt_includes_tool_creation_policy(tmp_path: Path) -> None:
    """Tool creation policy must be appended to every agent's system prompt."""
    agent = _load_agent("north", tmp_path)
    assert "create_tool" in agent._load_system_prompt(), "the prompt must include the tool creation policy"


# ---------------------------------------------------------------------------
# Context loading
# ---------------------------------------------------------------------------


async def test_pre_loaded_context_bypasses_store(tmp_path: Path) -> None:
    """When payload.context is set, _load_context must return it without touching the store."""
    agent = _load_agent("north", tmp_path)
    payload = AgentPayload(task_id="t1", prompt="x", context="pre-loaded research context")
    loaded = await agent._load_context(payload)
    assert loaded == "pre-loaded research context"


async def test_empty_context_store_produces_empty_context(tmp_path: Path) -> None:
    """When the context store has no documents, _load_context must return empty string."""
    agent = _load_agent("north", tmp_path)
    # tmp_path has no context docs - store returns empty strings
    payload = AgentPayload(task_id="t1", prompt="x")
    loaded = await agent._load_context(payload)
    assert isinstance(loaded, str)


async def test_context_loading_records_content_free_section_boundaries(tmp_path: Path) -> None:
    agent = _load_agent("north", tmp_path)
    payload = AgentPayload(task_id="t1", prompt="x", context="previous conversation")

    await agent._load_context(payload, selected_skills=[])

    assert payload.context_sections == {"caller_context": "previous conversation"}


async def test_engineering_context_includes_repository_evidence_identity(tmp_path: Path, monkeypatch) -> None:
    class Identity:
        def render(self) -> str:
            return "## Repository evidence identity\n- Git commit: `abc123`"

    monkeypatch.setattr("agents.base.repository_identity", lambda workspace: Identity())
    agent = _load_agent("north", tmp_path)
    agent.domain = "engineering"  # the feature is keyed on the domain
    payload = AgentPayload(task_id="repo-revision", prompt="inspect", workspace=str(tmp_path))

    loaded = await agent._load_context(payload, selected_skills=[])

    assert "Git commit: `abc123`" in loaded
    assert payload.context_sections["repository_revision"] in loaded


async def test_context_loading_emits_content_free_memory_telemetry(tmp_path: Path) -> None:
    from memory import MemoryContext, MemoryPrincipal

    class Memory:
        async def principal_for(self, name, domain):
            return MemoryPrincipal(
                name=name,
                domain=domain,
                allowed_domains=frozenset({"engineering", "general"}),
                allowed_fact_topics=frozenset({"preferences", "user"}),
            )

        async def recall(self, principal, prompt):
            return MemoryContext(facts=["the user has a private preference"], episodes=["a private prior task"])

    class RecordingStream:
        def __init__(self) -> None:
            self.events: list[tuple[str, dict]] = []

        async def emit(self, task_id: str, event: str, data: dict) -> None:
            self.events.append((event, data))

    agent = _load_agent("north", tmp_path)
    stream = RecordingStream()
    agent.deps.memory = Memory()
    agent.deps.stream_manager = stream

    await agent._load_context(AgentPayload(task_id="memory-profile", prompt="inspect"), selected_skills=[])

    telemetry = [data for event, data in stream.events if event == "memory_recalled"][0]
    assert telemetry["source_counts"] == {"facts": 1, "episodes": 1, "documents": 0}
    assert telemetry["fact_scope"] == ["preferences", "user"]
    assert telemetry["episode_scope"] == ["engineering", "general"]
    assert "private" not in str(telemetry)


async def test_a_finished_run_has_its_recalled_memory_judged_in_the_background(tmp_path: Path, monkeypatch) -> None:
    """#85: the judge gets the items this run was given, and the run does not keep them afterwards."""
    import agents.base as base_module
    from memory import MemoryContext, MemoryPrincipal

    class Memory:
        use_store = "counts"

        async def principal_for(self, name, domain):
            return MemoryPrincipal(name=name, domain=domain, allowed_domains=frozenset({"general"}))

        async def recall(self, principal, prompt):
            return MemoryContext(facts=["the user likes tea"], fact_ids=["f1"])

    calls: list[dict] = []
    monkeypatch.setattr(base_module, "judge_later", lambda router, runs, **kw: calls.append(kw))
    agent = _load_agent("north", tmp_path)
    agent.deps.memory = Memory()
    payload = AgentPayload(task_id="t1", run_id="r1", prompt="make tea")

    await agent._load_context(payload, selected_skills=[])
    agent._judge_memory_use(payload, "Here is your tea.")

    assert [i.id for i in calls[0]["items"]] == ["fact:f1"]
    assert calls[0]["answer"] == "Here is your tea." and calls[0]["counts"] == "counts"


# ---------------------------------------------------------------------------
# Task message structure
# ---------------------------------------------------------------------------


def test_task_message_includes_task_id(tmp_path: Path) -> None:
    """The user message built by the agent must include the task ID."""
    agent = _load_agent("north", tmp_path)
    payload = AgentPayload(task_id="task-abc-123", prompt="Implement login.")
    msg = agent._build_task_message(payload, context="", scored_tools=[])
    assert "task-abc-123" in msg


def test_task_message_names_this_tasks_notes_folder_in_north_home(tmp_path: Path, move_north_home) -> None:
    """The general prompt says to save notes there, so it must be a folder north lets agents write.

    The prompt used to say `~/.north/notes/<Task ID>/`, which north blocks when its
    home is elsewhere: "remember this" ended in "That path is blocked".
    """
    home = move_north_home(tmp_path / "data")
    agent = _load_agent("north", tmp_path)
    msg = agent._build_task_message(AgentPayload(task_id="t1", prompt="Save my plan."), context="", scored_tools=[])

    notes = msg.split("## Notes Directory\n", 1)[1].split("\n", 1)[0]
    assert notes == f"{home.resolve()}/notes/t1"
    assert resolve_path(f"{notes}/plan.md", None) is not None


def test_a_task_with_no_folder_chosen_is_told_so_instead_of_its_folder_being_called_the_workspace(
    tmp_path: Path,
) -> None:
    """Agents called their empty scratch folder "your workspace" and guessed a repository path (issue #76, M7)."""
    agent = _load_agent("north", tmp_path)
    own = AgentPayload(task_id="t1", prompt="whats this repo do", workspace=handoff_dir_for("t1"))
    chosen = AgentPayload(task_id="t1", prompt="whats this repo do", workspace="/srv/shop")

    folderless = agent._build_task_message(own, context="", scored_tools=[])
    with_folder = agent._build_task_message(chosen, context="", scored_tools=[])

    assert "workspace: none chosen" in folderless
    assert f"workspace: {handoff_dir_for('t1')}" not in folderless
    assert "- workspace: /srv/shop" in with_folder and "none chosen" not in with_folder


def test_task_message_includes_prompt(tmp_path: Path) -> None:
    agent = _load_agent("north", tmp_path)
    payload = AgentPayload(task_id="t1", prompt="Run the full test suite.")
    msg = agent._build_task_message(payload, context="", scored_tools=[])
    assert "Run the full test suite." in msg


# ---------------------------------------------------------------------------
# Side-effect marking for crash recovery (#3)
# ---------------------------------------------------------------------------


class _RecordingStore:
    def __init__(self) -> None:
        self.marked: list[str] = []

    async def mark_side_effect(self, task_id: str) -> None:
        self.marked.append(task_id)


def _tool_map():
    import unittest.mock as mock

    mutating = mock.MagicMock()
    mutating.is_mutating = True
    readonly = mock.MagicMock()
    readonly.is_mutating = False
    return {"write_file": mutating, "read_file": readonly}


async def test_a_tool_is_given_the_way_to_mark_its_task_as_acting(tmp_path):
    agent = _load_agent("north", tmp_path)
    store = _RecordingStore()
    agent._deps.running_task_store = store

    before_change = agent._before_change(AgentPayload(task_id="t1", prompt="p"))
    assert store.marked == [], "being able to act is not acting"

    await before_change()
    assert store.marked == ["t1"]


async def test_nothing_to_mark_without_a_store(tmp_path):
    agent = _load_agent("north", tmp_path)
    agent._deps.running_task_store = None

    assert agent._before_change(AgentPayload(task_id="t1", prompt="p")) is None


# ---------------------------------------------------------------------------
# Explicit tool requests always survive semantic selection
# ---------------------------------------------------------------------------


async def test_explicit_tool_name_never_dropped_by_semantic_filter(tmp_path):
    from unittest.mock import AsyncMock, MagicMock

    agent = _load_agent("north", tmp_path)

    def _tool(name: str):
        t = MagicMock()
        t.name = name
        t.description = f"Perform {name.replace('_', ' ')} operations"
        return t

    names = [
        "read_file",
        "patch_file",
        "check_types",
        "bash",
        "list_dir",
        "search_files",
        "glob",
        "write_file",
        "web_search",
        "fetch_url",
        "kasa",
        "git",
    ]
    agent._deps.tool_registry = MagicMock()
    agent._deps.tool_registry.available_tools.return_value = [_tool(n) for n in names]
    agent._deps.confidence_tracker = MagicMock()
    agent._deps.confidence_tracker.scores_for_agent = AsyncMock(return_value=[])

    selected = {
        t.name
        for t, _ in await agent._load_tools(
            AgentPayload(task_id="tools", prompt="Use read_file before implementing the change")
        )
    }

    assert "read_file" in selected
    assert "web_search" in selected


async def test_every_task_starts_with_the_same_tools_so_the_cached_prompt_matches(tmp_path: Path) -> None:
    """Tools come first in a cached prompt; a set picked per task wrote the prefix again every turn.

    Of 77 first calls within 5 minutes of another, 73 had a different set and read
    5.4% of their prompt from cache (2026-11-12 to 11-22).
    """
    agent = _load_agent("north", tmp_path)

    def _tool(name: str):
        t = MagicMock()
        t.name = name
        t.description = f"Perform {name.replace('_', ' ')} operations"
        return t

    names = ["web_search", "fetch_url", "write_file", "bash", "browser", "kasa", "take_photo", "update_plan"]
    agent._deps.tool_registry = MagicMock()
    agent._deps.tool_registry.available_tools.return_value = [_tool(name) for name in names]
    agent._deps.confidence_tracker = MagicMock()
    agent._deps.confidence_tracker.scores_for_agent = AsyncMock(return_value=[("kasa", 0.2), ("bash", 0.99)])

    async def loaded(prompt: str) -> list[str]:
        return [tool.name for tool, _ in await agent._load_tools(AgentPayload(task_id="t", prompt=prompt))]

    first = await loaded("Why do we use Q values and not V values?")
    second = await loaded("Explain the deadly triad")

    assert first == second, "the same tools, in the same order, whatever the question"
    assert set(first) == {"web_search", "fetch_url", "write_file", "bash", "browser", "update_plan"}
    assert "kasa" in await loaded("Use kasa to check the lights"), "a tool the task names is loaded"


async def test_find_tools_loads_a_missed_global_tool(tmp_path: Path) -> None:
    agent = _load_agent("north", tmp_path)
    photo = _AbsentFileTool()
    photo.name = "take_photo"
    photo.description = "Capture a photograph with a connected camera"
    agent._deps.tool_registry = ToolRegistry(auto_register=False)
    agent._deps.tool_registry.register(photo)
    agent._deps.tool_index = None
    tool_map: dict[str, Tool] = {}

    _, result_json, success, _ = await agent._execute_call(
        ToolCall(name="find_tools", call_id="find-1", params={"query": "capture a photograph"}),
        AgentPayload(task_id="find-tools", prompt="take a picture"),
        tool_map,
    )

    assert success is True
    assert "take_photo" in tool_map
    assert "take_photo" in result_json


async def test_multimodal_tool_image_context(tmp_path: Path) -> None:
    """If a tool returns image data on success, the agent loop appends a subsequent user message with the image."""
    import json

    from tools.base import Tool
    from tools.models import ToolOutput

    class MockVisionTool(Tool):
        name = "mock_vision"
        description = "takes a photo"

        def schema(self) -> dict:
            return {}

        async def run(self, inp: ToolInput) -> ToolOutput:
            return ToolOutput(
                success=True,
                data={
                    "path": "test.png",
                    "base64_image": "abcdef",
                    "mime_type": "image/png",
                },
            )

    agent = _load_agent("north", tmp_path)
    tool_map = {"mock_vision": MockVisionTool()}

    # 1. Verify _call_tool extracts base64_image and mime_type from result.data
    res_str, images = await agent._call_tool(tool_map, "mock_vision", {}, AgentPayload(task_id="t", prompt="p"))
    assert images == [("abcdef", "image/png")]
    parsed = json.loads(res_str)
    assert parsed["success"] is True
    # Ensure they are not in the serialized json to prevent context truncation
    assert "base64_image" not in parsed["data"]
    assert "mime_type" not in parsed["data"]

    # 2. Verify _execute_call yields the 4-tuple including images
    call = ToolCall(name="mock_vision", call_id="call_v1", params={})
    c, r_str, succ, imgs = await agent._execute_call(call, AgentPayload(prompt="p", task_id="t1"), tool_map)
    assert succ is True
    assert imgs == [("abcdef", "image/png")]

    # 3. Verify _append_tool_call_exchange appends the tool message AND subsequent user message with the image
    messages = []
    agent._append_tool_call_exchange(messages, [(call, r_str, succ, imgs)])

    assert len(messages) == 3
    # First: assistant tool calls
    assert messages[0]["role"] == "assistant"
    assert messages[0]["tool_calls"][0]["function"]["name"] == "mock_vision"
    # Second: tool message containing metadata JSON
    assert messages[1]["role"] == "tool"
    assert "test.png" in messages[1]["content"]
    assert messages[2]["content"][1]["image_url"]["url"] == "data:image/png;base64,abcdef"


@pytest.mark.asyncio
async def test_execute_calls_ordered_preserves_causal_chunks(tmp_path: Path) -> None:
    """Verify that a mutating call followed by a read executes in proper causal order."""
    from tools.base import Tool
    from tools.models import ToolOutput

    execution_order: list[str] = []

    class WriteTool(Tool):
        name = "write_tool"
        is_mutating = True
        description = "Write something."
        parameters_schema = {"type": "object", "properties": {}}

        async def run(self, input: ToolInput) -> ToolOutput:
            execution_order.append("write")
            return ToolOutput(success=True, data={"written": True})

    class ReadTool(Tool):
        name = "read_tool"
        is_mutating = False
        description = "Read something."
        parameters_schema = {"type": "object", "properties": {}}

        async def run(self, input: ToolInput) -> ToolOutput:
            execution_order.append("read")
            return ToolOutput(success=True, data={"read": True})

    agent = _load_agent("north", tmp_path)
    from config.approval_mode import ApprovalMode
    from tests.conftest import bind_approvals

    tool_map = {"write_tool": bind_approvals(WriteTool(), ApprovalMode.YOLO), "read_tool": ReadTool()}

    calls = [
        ToolCall(name="write_tool", call_id="c1", params={}),
        ToolCall(name="read_tool", call_id="c2", params={}),
    ]

    results = await agent._execute_calls_ordered(calls, AgentPayload(prompt="test", task_id="t1"), tool_map)
    assert len(results) == 2
    assert execution_order == ["write", "read"]


async def test_browser_reads_do_not_run_while_a_human_handoff_waits(tmp_path: Path) -> None:
    from approval.interaction import UserInteraction
    from approval.models import ApprovalDecision
    from approval.store import ApprovalStore

    reads: list[str] = []

    class BrowserRead(Tool):
        name = "browser_read"
        is_mutating = False
        description = "Inspect the browser."
        parameters_schema = {"type": "object", "properties": {}}

        async def run(self, input: ToolInput) -> ToolOutput:
            reads.append(input.params["stage"])
            return ToolOutput(success=True)

    store = ApprovalStore()
    agent = _load_agent("north", tmp_path)
    agent.deps.interaction = UserInteraction(store)
    calls = [
        ToolCall(name="browser_read", call_id="before", params={"stage": "before"}),
        ToolCall(
            name="ask_user",
            call_id="login",
            params={"question": "Finish sign-in, then choose Done.", "requires_user_action": True},
        ),
        ToolCall(name="browser_read", call_id="after", params={"stage": "after"}),
    ]
    work = asyncio.create_task(
        agent._execute_calls_ordered(calls, AgentPayload(task_id="t1", prompt="Draft"), {"browser_read": BrowserRead()})
    )
    try:
        await wait_until(store.pending, what="the sign-in card", task=work)
        assert reads == ["before"]
        assert not work.done()
        [card] = store.pending()
        store.resolve(card.id, ApprovalDecision.ANSWERED, chosen_option="Done")
        results = await asyncio.wait_for(work, timeout=5)
        assert reads == ["before", "after"]
        assert [result[0].call_id for result in results] == ["before", "login", "after"]
    finally:
        if not work.done():
            work.cancel()
        await asyncio.gather(work, return_exceptions=True)


async def test_a_tool_that_takes_the_workspace_lock_itself_is_not_run_under_it(tmp_path: Path) -> None:
    """`coding_agent` lands a change under the workspace lock; the loop holding it too waited for itself for ever."""
    import asyncio

    from config.approval_mode import ApprovalMode
    from tests.conftest import bind_approvals
    from tools.base import Tool
    from tools.models import ToolOutput
    from utils.workspace_lock import workspace_lock

    class LandsItself(Tool):
        name = "lands_itself"
        is_mutating = True
        locks_workspace_itself = True
        description = "Takes the lock for its own step."
        parameters_schema = {"type": "object", "properties": {}}

        async def run(self, input: ToolInput) -> ToolOutput:
            async with workspace_lock(str(tmp_path)):
                return ToolOutput(success=True, data={"landed": True})

    class HoldsItsLock(LandsItself):
        name = "holds_its_lock"
        locks_workspace_itself = False  # an ordinary mutating tool: the loop serializes it under the lock

    agent = _load_agent("north", tmp_path)
    payload = AgentPayload(prompt="test", task_id="t1", workspace=str(tmp_path))
    tool_map = {"lands_itself": bind_approvals(LandsItself(), ApprovalMode.YOLO)}

    results = await asyncio.wait_for(
        agent._execute_calls_ordered([ToolCall(name="lands_itself", call_id="c1", params={})], payload, tool_map), 5
    )

    assert results[0][2] is True, "it ran and landed"

    # The ordinary case is still serialized under the lock, which is why the flag exists.
    ordinary = {"holds_its_lock": bind_approvals(HoldsItsLock(), ApprovalMode.YOLO)}
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            agent._execute_calls_ordered([ToolCall(name="holds_its_lock", call_id="c2", params={})], payload, ordinary),
            1,
        )


async def test_append_tool_call_exchange_contiguous_tool_roles_with_visuals(tmp_path: Path) -> None:
    """All role='tool' messages must precede any visual user messages for OpenAI protocol compliance."""
    agent = _load_agent("north", tmp_path)
    messages: list[dict] = []

    results = [
        (ToolCall(name="take_screenshot", call_id="c1", params={}), "ok", True, [("b64img", "image/png")]),
        (ToolCall(name="read_file", call_id="c2", params={}), "file content", True, []),
    ]

    agent._append_tool_call_exchange(messages, results)

    # Message structure:
    # 0: assistant tool_calls
    # 1: tool c1
    # 2: tool c2
    # 3: user visual context
    assert len(messages) == 4
    assert messages[0]["role"] == "assistant"
    assert len(messages[0]["tool_calls"]) == 2
    assert messages[1]["role"] == "tool"
    assert messages[1]["tool_call_id"] == "c1"
    assert messages[2]["role"] == "tool"
    assert messages[2]["tool_call_id"] == "c2"
    assert messages[3]["role"] == "user"
    assert "image_url" in messages[3]["content"][1]["type"]


async def test_load_tools_no_cap_and_skill_tool_inclusion(tmp_path: Path) -> None:
    """_load_tools must not arbitrarily truncate to 10 and must include tools required by active skills."""
    from unittest.mock import AsyncMock, MagicMock

    from skills.models import Skill

    agent = _load_agent("north", tmp_path)

    def _tool(name: str):
        t = MagicMock()
        t.name = name
        return t

    # Register 15 tools
    names = [
        "read_file",
        "patch_file",
        "check_types",
        "bash",
        "list_dir",
        "search_files",
        "glob",
        "write_file",
        "web_search",
        "fetch_url",
        "kasa",
        "git",
        "take_screenshot",
        "take_photo",
        "custom_tool",
    ]
    agent._deps.tool_registry = MagicMock()
    agent._deps.tool_registry.available_tools.return_value = [_tool(n) for n in names]
    agent._deps.confidence_tracker = MagicMock()
    agent._deps.confidence_tracker.scores_for_agent = AsyncMock(return_value=[])

    # Fake skill that mentions take_screenshot
    fake_skill = Skill(
        name="screen-inspection",
        description="Inspect what is on the screen using take_screenshot",
        body="Use take_screenshot to capture desktop displays.",
        directory=tmp_path,
        domains=frozenset({"general"}),
    )
    skill_registry = MagicMock()
    skill_registry.all.return_value = [fake_skill]
    skill_registry.get.return_value = fake_skill
    agent._deps.skill_registry = skill_registry

    # run() selects once and passes the result in; do the same here.
    required = await agent._load_tools(
        AgentPayload(task_id="tools", prompt="check my screen", skills=["screen-inspection"]),
        await agent._select_skills("check my screen", ["screen-inspection"]),
    )
    ordinary = await agent._load_tools(
        AgentPayload(task_id="tools", prompt="check my screen"), await agent._select_skills("check my screen")
    )
    required_names = {t.name for t, _ in required}
    ordinary_names = {t.name for t, _ in ordinary}

    # A required skill adds the tools it names; any other tool loads when it is called.
    assert "take_screenshot" in required_names
    assert "take_photo" not in required_names
    # An ordinary task starts with the fixed set, so its cached prompt is the same in every task.
    assert "take_screenshot" not in ordinary_names


async def test_flow_skill_contract_hard_limits_tools_and_find_tools(tmp_path: Path) -> None:
    """A required skill's allowlist cannot be widened by retrieval or find_tools."""
    from unittest.mock import AsyncMock, MagicMock

    agent = _load_agent("north", tmp_path)

    def _tool(name: str):
        tool = MagicMock()
        tool.name = name
        tool.description = f"Use {name}."
        return tool

    catalog = [_tool("browser"), _tool("write_file"), _tool("git")]
    agent._deps.tool_registry = MagicMock()
    agent._deps.tool_registry.available_tools.return_value = catalog
    agent._deps.confidence_tracker = MagicMock()
    agent._deps.confidence_tracker.scores_for_agent = AsyncMock(return_value=[])

    payload = AgentPayload(
        task_id="contract-tools",
        prompt="Browse and then write a file",
        allowed_tools=["browser"],
    )
    loaded = await agent._load_tools(payload, [])
    tool_map = {tool.name: tool for tool, _score in loaded}
    result = await agent._find_tools({"query": "write_file"}, tool_map, payload.allowed_tools)

    assert set(tool_map) == {"browser"}
    assert not json.loads(result)["success"]
    assert "write_file" not in tool_map


async def test_only_explicit_test_skills_can_load_candidate_procedures(tmp_path: Path) -> None:
    from skills.models import Skill

    agent = _load_agent("north", tmp_path)
    skill = Skill(
        name="custom",
        description="Use when reviewing custom items.",
        body="Required private procedure",
        directory=tmp_path,
        status="candidate",
        domains=frozenset({"general"}),
    )
    registry = MagicMock()
    registry.get.return_value = skill
    registry.all.return_value = [skill]
    agent._deps.skill_registry = registry
    with pytest.raises(ValueError, match="not active"):
        await agent._select_skills("review", ["custom"])
    selected = await agent._select_skills("review", ["custom"], allow_candidates=True)
    block = await agent._load_skills_block(
        AgentPayload(task_id="test", prompt="review", skills=["custom"], allow_candidate_skills=True), selected
    )
    assert "Required private procedure" in block
    assert await agent._select_skills("review", allow_candidates=True) == []


# ---------------------------------------------------------------------------
# Failure kinds - "that isn't there" is not a broken tool
# ---------------------------------------------------------------------------


def _registering(agent, tool):
    """Put *tool* in the agent's registry, available to every agent."""
    agent._deps.tool_registry.register(tool)
    return agent


class _AbsentFileTool(Tool):
    """Answers "not found" correctly - a working tool, not a broken one."""

    name = "read_file"
    description = "read a file"
    parameters_schema = {"type": "object", "properties": {}}

    async def run(self, input: ToolInput) -> ToolOutput:
        return ToolOutput(success=False, error="File not found: /nope", failure_kind="not_found")


class _BrokenTool(Tool):
    name = "read_file"
    description = "read a file"
    parameters_schema = {"type": "object", "properties": {}}

    async def run(self, input: ToolInput) -> ToolOutput:
        return ToolOutput(success=False, error="disk exploded")


def _call_then_finish(tool_name: str):
    class Router(MockInferenceRouter):
        calls = 0

        async def complete_with_tools(self, request, token_callback=None):
            Router.calls += 1
            if Router.calls == 1:
                return ToolCallResponse(
                    type="tool_calls",
                    calls=[ToolCall(name=tool_name, call_id="c1", params={})],
                    model_used="mock",
                    tokens_in=1,
                    tokens_out=1,
                )
            return ToolCallResponse(
                type="message", content="done", calls=[], model_used="mock", tokens_in=1, tokens_out=1
            )

    Router.calls = 0
    return Router()


async def test_not_found_does_not_count_against_the_tool(tmp_path: Path) -> None:
    """`read_file` decayed to the lowest-ranked tool the researcher had, purely
    from being asked whether an optional file existed and answering correctly."""
    agent = _load_agent("north", tmp_path, _call_then_finish("read_file"))
    _registering(agent, _AbsentFileTool())
    before = await agent._deps.confidence_tracker.get_score("north", "read_file")

    await agent.run(AgentPayload(task_id="t-nf", prompt="Look for a file."))
    await asyncio.sleep(0.05)  # confidence is recorded on a spawned task

    after = await agent._deps.confidence_tracker.get_score("north", "read_file")
    assert after == before, "answering 'not found' is not a malfunction"


async def test_a_real_tool_error_still_counts_against_the_tool(tmp_path: Path) -> None:
    agent = _load_agent("north", tmp_path, _call_then_finish("read_file"))
    _registering(agent, _BrokenTool())
    before = await agent._deps.confidence_tracker.get_score("north", "read_file")

    await agent.run(AgentPayload(task_id="t-err", prompt="Look for a file."))
    await asyncio.sleep(0.05)

    after = await agent._deps.confidence_tracker.get_score("north", "read_file")
    assert after < before, "a tool that actually broke must lose confidence"


# ---------------------------------------------------------------------------
# A tool updated during the task
# ---------------------------------------------------------------------------


class _Lamp(Tool):
    """One version of a tool north wrote; `ran` records which version answered each call."""

    name = "lamp"
    description = "switch the lamp"
    parameters_schema = {"type": "object", "properties": {}}
    ran: list[str] = []

    def __init__(self, version: str) -> None:
        self.version = version

    async def run(self, input: ToolInput) -> ToolOutput:
        _Lamp.ran.append(self.version)
        return ToolOutput(success=True, data={"version": self.version})


class _Update(Tool):
    """Puts a new version of the lamp in the registry, as create_tool does when it activates an update."""

    name = "update_lamp"
    description = "update the lamp tool"
    parameters_schema = {"type": "object", "properties": {}}

    def __init__(self, registry: ToolRegistry) -> None:
        self.registry = registry

    async def run(self, input: ToolInput) -> ToolOutput:
        self.registry.register(_Lamp("v2"))
        return ToolOutput(success=True, data={"updated": True})


def _calls_in_turns(*names: str):
    class Router(MockInferenceRouter):
        turn = 0

        async def complete_with_tools(self, request, token_callback=None):
            Router.turn += 1
            if Router.turn <= len(names):
                name = names[Router.turn - 1]
                call = ToolCall(name=name, call_id=f"c{Router.turn}", params={})
                return ToolCallResponse(type="tool_calls", calls=[call], model_used="mock", tokens_in=1, tokens_out=1)
            return ToolCallResponse(
                type="message", content="done", calls=[], model_used="mock", tokens_in=1, tokens_out=1
            )

    return Router()


async def test_a_tool_updated_during_the_task_answers_the_next_call_with_its_new_version(tmp_path: Path) -> None:
    """In the one-prompt Kasa rebuild, north rewrote its tool 18 times in one task, but the task kept calling
    the version it called first: its own test calls never ran a fix, so it kept rewriting for 20 minutes."""
    agent = _load_agent("north", tmp_path, _calls_in_turns("lamp", "update_lamp", "lamp"))
    registry = agent._deps.tool_registry
    registry.register(_Lamp("v1"))
    registry.register(_Update(registry))
    _Lamp.ran = []

    await agent.run(AgentPayload(task_id="t-update", prompt="Fix the lamp tool and try it."))

    assert _Lamp.ran == ["v1", "v2"]


# ---------------------------------------------------------------------------
# Prompt-cache prefix stability
#
# A cache is a prefix match, so one changed byte near the front throws the whole
# thing away with no error raised - the only symptom is the reuse count sitting
# at zero (see inference/usage.py). These invariants are what keep the prefix
# stable, and nothing else would notice if they broke.
# ---------------------------------------------------------------------------


class _CapturingRouter(MockInferenceRouter):
    def __init__(self) -> None:
        super().__init__()
        self.tool_names: list[str] = []
        self.system_prompt: str = ""
        self.user_prompt: str = ""

    async def complete_with_tools(self, request, token_callback=None):
        self.tool_names = [t.get("function", {}).get("name", "") for t in (request.tools or [])]
        self.system_prompt = next((m["content"] for m in request.messages if m.get("role") == "system"), "")
        self.user_prompt = next((m["content"] for m in request.messages if m.get("role") == "user"), "")
        return ToolCallResponse(type="message", content="ok", calls=[], model_used="mock", tokens_in=1, tokens_out=1)


async def _capture(tmp_path: Path, scores: list[tuple[str, float]]) -> _CapturingRouter:
    router = _CapturingRouter()
    agent = _load_agent("north", tmp_path, router)
    for name in ("alpha_tool", "beta_tool", "gamma_tool"):
        tool = _AbsentFileTool()
        tool.name = name
        agent._deps.tool_registry.register(tool)
    agent._deps.confidence_tracker = MagicMock()
    agent._deps.confidence_tracker.scores_for_agent = AsyncMock(return_value=scores)
    agent._deps.confidence_tracker.record_use = AsyncMock(return_value=0.5)
    await agent.run(AgentPayload(task_id="t-cache", prompt="hello"))
    return router


async def test_tool_order_on_the_wire_ignores_confidence(tmp_path: Path) -> None:
    """Ranking tools by a score that moves on every call rewrote the prefix."""
    high_alpha = await _capture(tmp_path, [("alpha_tool", 0.9), ("beta_tool", 0.2), ("gamma_tool", 0.1)])
    high_gamma = await _capture(tmp_path, [("alpha_tool", 0.1), ("beta_tool", 0.2), ("gamma_tool", 0.9)])

    registry_tools = [n for n in high_alpha.tool_names if n.endswith("_tool")]
    assert registry_tools == sorted(registry_tools), "wire order must be by name"
    assert high_alpha.tool_names == high_gamma.tool_names, (
        "a confidence change must not reorder the tool definitions in the prefix"
    )


async def test_dynamic_clock_is_after_the_cached_prefix(tmp_path: Path) -> None:
    """The system stays stable while fresh runtime metadata sits beside the task."""
    import re as _re

    router = await _capture(tmp_path, [])
    assert router.system_prompt, "expected a system prompt"
    assert not _re.search(r"\d{2}:\d{2}", router.system_prompt), (
        f"system prompt still carries a clock: {router.system_prompt[:200]!r}"
    )
    assert "local_time:" not in router.system_prompt
    assert "trusted factual metadata" in router.system_prompt
    assert "<north_runtime_context>" in router.user_prompt
    assert _re.search(r"local_time: \d{4}-\d{2}-\d{2}T\d{2}:\d{2}[+-]\d{2}:\d{2}", router.user_prompt)
    assert router.user_prompt.index("<north_runtime_context>") < router.user_prompt.index("## Task\nhello")


class _RateLimitedOnce(MockInferenceRouter):
    """Answers a tool call, then is rate limited `limits` times, then answers with a message."""

    def __init__(self, limits: int, retry_after: float | None) -> None:
        self.limits = limits
        self.retry_after = retry_after
        self.calls = 0

    async def complete_with_tools(self, request, token_callback=None):
        from inference.exceptions import AllModelsRateLimitedError

        self.calls += 1
        if self.calls == 1:
            return ToolCallResponse(
                type="tool_calls", calls=[ToolCall(name="count_me", call_id="c1", params={})], model_used="mock"
            )
        if self.limits > 0:
            self.limits -= 1
            raise AllModelsRateLimitedError("No model could serve general - 1 model is rate limited", self.retry_after)
        return ToolCallResponse(type="message", content="done", calls=[], model_used="mock")


class _CountingTool(Tool):
    name = "count_me"
    description = "Counts how often it runs."
    parameters_schema = {"type": "object", "properties": {}}
    runs = 0

    async def run(self, input: ToolInput) -> ToolOutput:
        type(self).runs += 1
        return ToolOutput(success=True, data={"ok": True})


@pytest.fixture
def no_rate_limit_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    import agents.agentic_llm_agent as module

    monkeypatch.setattr(module, "_RATE_LIMIT_GRACE_SECONDS", 0.0, raising=False)
    _CountingTool.runs = 0


async def test_a_short_rate_limit_mid_run_is_waited_out_and_earlier_steps_are_kept(
    tmp_path: Path, no_rate_limit_grace
) -> None:
    router = _RateLimitedOnce(limits=2, retry_after=0.01)
    agent = _load_agent("north", tmp_path, router)
    agent.deps.tool_registry.register(_CountingTool())

    result = await agent.run(AgentPayload(task_id="t1", prompt="count once"))

    assert result.output == "done"
    assert _CountingTool.runs == 1
    assert router.calls == 4


async def test_a_rate_limit_with_no_retry_time_still_fails_the_run(tmp_path: Path, no_rate_limit_grace) -> None:
    from inference.exceptions import AllModelsRateLimitedError

    agent = _load_agent("north", tmp_path, _RateLimitedOnce(limits=1, retry_after=None))
    agent.deps.tool_registry.register(_CountingTool())

    with pytest.raises(AllModelsRateLimitedError):
        await agent.run(AgentPayload(task_id="t1", prompt="count once"))


async def test_a_rate_limit_that_outlasts_the_waits_fails_the_run(tmp_path: Path, no_rate_limit_grace) -> None:
    from inference.exceptions import AllModelsRateLimitedError

    agent = _load_agent("north", tmp_path, _RateLimitedOnce(limits=10, retry_after=0.01))
    agent.deps.tool_registry.register(_CountingTool())

    with pytest.raises(AllModelsRateLimitedError):
        await agent.run(AgentPayload(task_id="t1", prompt="count once"))
