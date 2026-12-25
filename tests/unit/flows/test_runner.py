"""Tests for resumable skill-based flow execution."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from agents.models import AgentResult
from approval import ApprovalDecision
from flows.registry import FlowRegistry
from flows.store import FlowRunStore
from skills.registry import SkillRegistry
from tools.models import ToolInput
from tools.universal.flow_runner import FlowRunner, _resolve_inputs
from tools.universal.run_flow import RunFlowTool
from utils.time import localnow


class FakeAgent:
    name = "north"
    domain = "general"
    config = SimpleNamespace()

    def __init__(self) -> None:
        self.payloads = []

    async def run(self, payload):
        self.payloads.append(payload)
        value = "hello" if len(self.payloads) == 1 else "done"
        return AgentResult(
            output=value,
            summary=f"completed {payload.skills[0]}",
            data={"value": value},
            tools_used=["echo"],
        )


class FakeAgents:
    def __init__(self, agent: FakeAgent) -> None:
        self.agent = agent

    @property
    def north(self):
        return self.agent

    def get(self, name: str):
        if name != self.agent.name:
            raise KeyError(name)
        return self.agent


class ApprovingInteraction:
    async def request_approval_status(self, **kwargs):
        return ApprovalDecision.APPROVED


# Issue #130: a run input with no value stopped the run before the model started. A schedule gives a
# run no inputs, so a flow that kept its folder in `${inputs.folder}` passed its test and stopped each day.
_ONE_RUN_INPUT = """name: demo
description: One bounded review
steps:
  - name: first
    skill: review-item
    instructions: Review the item.
    approval: before_step
    inputs:
      value: ${inputs.value}
      limit: 5
"""


def _with_inputs(skills: SkillRegistry, schema: dict) -> SkillRegistry:
    """*skills* with the review skill's input schema replaced by *schema*."""
    skill = skills.get("review-item")
    skills._skills[skill.name] = replace(skill, execution=replace(skill.execution, inputs=schema))
    return skills


async def test_a_run_input_with_no_value_does_not_stop_the_step(tmp_path):
    agent = FakeAgent()
    store = FlowRunStore(tmp_path / "runs.db")
    runner = FlowRunner(
        _flow(tmp_path, _ONE_RUN_INPUT), FakeAgents(agent), _skills(tmp_path), store, ApprovingInteraction()
    )

    run = await runner.run("demo", inputs={})

    assert run.status == "completed"
    prompt = agent.payloads[0].prompt
    # The input is left out, and the model is told to use the skill's default or to ask.
    assert 'Resolved inputs:\n{\n  "limit": 5\n}\n\n' in prompt
    assert "No value was given for: value." in prompt
    assert "state a default, use it" in prompt
    assert "ask with ask_user" in prompt
    assert "Do not invent a value." in prompt
    assert "${inputs.value}" not in prompt


async def test_a_required_input_with_no_value_does_not_stop_the_step(tmp_path):
    skills = _with_inputs(
        _skills(tmp_path),
        {
            "type": "object",
            "properties": {"value": {"type": "string"}, "limit": {"type": "integer"}},
            "required": ["value", "limit"],
            "additionalProperties": False,
        },
    )
    agent = FakeAgent()
    store = FlowRunStore(tmp_path / "runs.db")
    runner = FlowRunner(_flow(tmp_path, _ONE_RUN_INPUT), FakeAgents(agent), skills, store, ApprovingInteraction())

    run = await runner.run("demo", inputs={}, test_mode=True)

    assert run.status == "completed"
    assert "No value was given for: value." in agent.payloads[0].prompt


async def test_a_step_with_every_value_is_told_nothing_about_missing_values(tmp_path):
    agent = FakeAgent()
    store = FlowRunStore(tmp_path / "runs.db")
    runner = FlowRunner(
        _flow(tmp_path, _ONE_RUN_INPUT), FakeAgents(agent), _skills(tmp_path), store, ApprovingInteraction()
    )

    await runner.run("demo", inputs={"value": "one item"}, test_mode=True)

    assert "No value was given" not in agent.payloads[0].prompt
    assert '"value": "one item"' in agent.payloads[0].prompt


@pytest.mark.parametrize(
    ("given", "problem"),
    [
        ({"limit": "five"}, "inputs.limit must be integer"),
        ({"item": {"url": "https://example.com", "extra": 1}}, "inputs.item.extra is not declared"),
    ],
)
async def test_a_wrong_value_still_stops_the_step_when_another_value_is_missing(tmp_path, given, problem):
    registry = _flow(
        tmp_path,
        """name: demo
description: One bounded review
steps:
  - name: first
    skill: review-item
    inputs:
      value: ${inputs.value}
      limit: ${inputs.limit}
      item: ${inputs.item}
""",
    )
    skills = _with_inputs(
        _skills(tmp_path),
        {
            "type": "object",
            "properties": {
                "value": {"type": "string"},
                "limit": {"type": "integer"},
                "item": {"type": "object", "properties": {"url": {"type": "string"}}, "additionalProperties": False},
            },
            "required": ["value"],
        },
    )
    agent = FakeAgent()
    runner = FlowRunner(registry, FakeAgents(agent), skills, FlowRunStore(tmp_path / "runs.db"))

    run = await runner.run("demo", inputs=given, test_mode=True)

    assert run.status == "paused"
    assert problem in run.error
    assert "is required" not in run.error  # `value` has no value, and that is not the error
    assert agent.payloads == []


@pytest.mark.parametrize(
    "step_text",
    [
        "    inputs:\n      value: ${steps.earlier.result.value}\n",
        "    instructions: Review ${steps.earlier.result.value}.\n",
    ],
)
async def test_a_missing_output_of_an_earlier_step_still_stops_the_step(tmp_path, step_text):
    head = "name: demo\ndescription: One bounded review\nsteps:\n  - name: first\n    skill: review-item\n"
    registry = _flow(tmp_path, head + step_text)
    agent = FakeAgent()
    runner = FlowRunner(registry, FakeAgents(agent), _skills(tmp_path), FlowRunStore(tmp_path / "runs.db"))

    run = await runner.run("demo", inputs={}, test_mode=True)

    assert run.status == "paused"
    assert "Missing input reference ${steps.earlier.result.value}" in run.error
    assert agent.payloads == []


def test_an_input_with_no_value_is_left_out_at_any_depth():
    left_out: dict[str, str] = {}

    resolved = _resolve_inputs(
        {
            "folder": "${inputs.folder}",
            "filter": {"since": "${inputs.since}", "max": 5},
            "sources": ["${inputs.feed}", "saved"],
            "topic": "${inputs.topic}",
        },
        {"topic": "sleep"},
        [],
        left_out,
    )

    assert resolved == {"filter": {"max": 5}, "sources": ["saved"], "topic": "sleep"}
    assert left_out == {"inputs.folder": "folder", "inputs.filter.since": "since", "inputs.sources[0]": "feed"}


async def test_resolved_runtime_inputs_are_checked_against_the_skill_schema(tmp_path):
    registry = _flow(
        tmp_path,
        """name: demo
description: One bounded review
steps:
  - name: first
    skill: review-item
    inputs:
      value: ${inputs.value}
""",
    )
    skills = _skills(tmp_path)
    skill = skills.get("review-item")
    skills._skills[skill.name] = replace(
        skill,
        execution=replace(
            skill.execution,
            inputs={"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]},
        ),
    )
    agent = FakeAgent()
    runner = FlowRunner(registry, FakeAgents(agent), skills, FlowRunStore(tmp_path / "runs.db"))

    bad = await runner.run("demo", inputs={"value": False})
    assert bad.status == "paused" and "inputs.value must be string" in bad.error
    assert agent.payloads == []
    good = await runner.run("demo", inputs={"value": "one item"})
    assert good.status == "completed" and len(agent.payloads) == 1


async def test_candidate_skill_can_be_tested_without_becoming_active(tmp_path):
    registry = _flow(
        tmp_path,
        """name: demo
description: Custom candidate
status: candidate
steps:
  - name: first
    skill: review-item
""",
    )
    skills = _skills(tmp_path)
    skill = skills.get("review-item")
    skills._skills[skill.name] = replace(skill, status="candidate")
    agent = FakeAgent()
    runner = FlowRunner(registry, FakeAgents(agent), skills, FlowRunStore(tmp_path / "runs.db"))
    import pytest

    with pytest.raises(ValueError, match="not active"):
        await runner.run("demo")
    run = await runner.run("demo", test_mode=True)
    assert run.status == "completed"
    assert agent.payloads[0].allow_candidate_skills
    assert skills.get("review-item").status == "candidate"


def _skills(tmp_path) -> SkillRegistry:
    directory = tmp_path / "skills" / "review-item"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        """---
name: review-item
description: "Use when reviewing one item."
domains: [general]
execution:
  agent: general
  tools: []
  approval: never
  inputs:
    type: object
    properties: {}
    additionalProperties: true
  outputs:
    type: object
    properties: {}
    additionalProperties: true
  success_criteria:
    - A structured review result was returned.
---
# Review item

Inspect the supplied item and return a structured result.
""",
        encoding="utf-8",
    )
    return SkillRegistry(tmp_path / "skills")


def _flow(tmp_path, text: str):
    flow_dir = tmp_path / "flows" / "demo"
    flow_dir.mkdir(parents=True)
    (flow_dir / "FLOW.yaml").write_text(text, encoding="utf-8")
    return FlowRegistry(tmp_path / "flows")


def _users_flow(tmp_path, text: str):
    """*text* as a flow the user made, not one north ships."""
    flow_dir = tmp_path / "learned" / "demo"
    flow_dir.mkdir(parents=True)
    (flow_dir / "FLOW.yaml").write_text(text, encoding="utf-8")
    return FlowRegistry(tmp_path / "flows", tmp_path / "learned")


async def test_runner_executes_skills_and_persists_outputs(tmp_path):
    registry = _flow(
        tmp_path,
        """name: demo
description: Demo flow
steps:
  - name: first
    skill: review-item
    instructions: Review the first item.
    approval: never
    inputs:
      value: hello
  - name: second
    skill: review-item
    instructions: Review the prior result.
    approval: never
    inputs:
      value: ${steps.first.result.value}
""",
    )
    skills = _skills(tmp_path)
    agent = FakeAgent()
    runner = FlowRunner(registry, FakeAgents(agent), skills, FlowRunStore(tmp_path / "runs.db"))

    run = await runner.run("demo", inputs={})

    assert run.status == "completed"
    assert run.current_step == 2
    assert [item["skill"] for item in run.outputs] == ["review-item", "review-item"]
    assert '"value": "hello"' in agent.payloads[1].prompt
    assert agent.payloads[0].skills == ["review-item"]
    # The skill lists no tools; every step still has read_tool_output (issue #82, item 4).
    assert agent.payloads[0].allowed_tools == ["read_tool_output"]
    assert agent.payloads[0].mutation_policy == "deny"


async def test_runner_pauses_before_always_approved_step_and_resumes_at_checkpoint(tmp_path):
    registry = _flow(
        tmp_path,
        """name: demo
description: Demo flow
steps:
  - name: first
    skill: review-item
    instructions: Inspect safely.
    approval: never
  - name: second
    skill: review-item
    instructions: Perform the approved operation.
    approval: always
""",
    )
    skills = _skills(tmp_path)
    agent = FakeAgent()
    runner = FlowRunner(registry, FakeAgents(agent), skills, FlowRunStore(tmp_path / "runs.db"))

    paused = await runner.run("demo")
    resumed = await runner.run("demo", run_id=paused.run_id)

    assert paused.status == "paused"
    assert paused.current_step == 1
    assert resumed.status == "paused"
    assert len(resumed.outputs) == 1


async def test_runner_maps_approval_modes_to_server_owned_mutation_policies(tmp_path):
    registry = _flow(
        tmp_path,
        """name: demo
description: Approval policies
steps:
  - name: guarded
    skill: review-item
    instructions: Change only after approval.
    approval: on_mutation
  - name: preapproved
    skill: review-item
    instructions: Run after approving the complete step.
    approval: always
""",
    )
    skills = _skills(tmp_path)
    agent = FakeAgent()
    runner = FlowRunner(
        registry,
        FakeAgents(agent),
        skills,
        FlowRunStore(tmp_path / "runs.db"),
        ApprovingInteraction(),
    )

    run = await runner.run("demo")

    assert run.status == "completed"
    # Neither step restricts changes: each change the guarded step makes is put
    # to the approval layer by Tool.execute, and "before_step" asked once up front.
    assert [payload.mutation_policy for payload in agent.payloads] == ["allow", "allow"]


async def test_runner_refuses_to_resume_after_a_referenced_skill_changes(tmp_path):
    registry = _flow(
        tmp_path,
        """name: demo
description: Skill fingerprint
steps:
  - name: inspect
    skill: review-item
    instructions: Inspect the item.
    approval: always
""",
    )
    skills = _skills(tmp_path)
    runner = FlowRunner(registry, FakeAgents(FakeAgent()), skills, FlowRunStore(tmp_path / "runs.db"))
    paused = await runner.run("demo")

    skill_file = tmp_path / "skills" / "review-item" / "SKILL.md"
    skill_file.write_text(skill_file.read_text(encoding="utf-8") + "\nNew required behavior.\n", encoding="utf-8")
    skills.reload()

    try:
        await runner.run("demo", run_id=paused.run_id)
    except ValueError as exc:
        assert "skill" in str(exc)
        assert "changed" in str(exc)
    else:
        raise AssertionError("expected changed skill to invalidate the in-progress flow run")


async def test_runner_surfaces_approval_and_continues_when_approved(tmp_path):
    registry = _flow(
        tmp_path,
        """name: demo
description: Demo flow
steps:
  - name: approve-me
    skill: review-item
    instructions: Run the approved review.
    approval: always
""",
    )
    skills = _skills(tmp_path)
    agent = FakeAgent()
    runner = FlowRunner(
        registry,
        FakeAgents(agent),
        skills,
        FlowRunStore(tmp_path / "runs.db"),
        ApprovingInteraction(),
    )

    run = await runner.run("demo")

    assert run.status == "completed"
    assert run.current_step == 1


async def test_run_flow_tool_returns_checkpoint(tmp_path):
    registry = _flow(
        tmp_path,
        """name: demo
description: Demo flow
steps:
  - name: first
    skill: review-item
    instructions: Inspect one item.
    approval: never
""",
    )
    skills = _skills(tmp_path)
    runner = FlowRunner(
        registry,
        FakeAgents(FakeAgent()),
        skills,
        FlowRunStore(tmp_path / "runs.db"),
    )
    tool = RunFlowTool(runner)

    out = await tool.run(ToolInput(params={"name": "demo"}))

    assert out.success
    assert out.data["status"] == "completed"
    assert out.data["current_step"] == 1


async def test_a_run_records_what_started_it(tmp_path):
    registry = _flow(
        tmp_path,
        """name: demo
description: Demo flow
steps:
  - name: first
    skill: review-item
    instructions: Inspect one item.
    approval: never
""",
    )
    store = FlowRunStore(tmp_path / "runs.db")
    runner = FlowRunner(registry, FakeAgents(FakeAgent()), _skills(tmp_path), store)
    tool = RunFlowTool(runner)

    manual = await tool.run(ToolInput(params={"name": "demo"}))
    test = await tool.run(ToolInput(params={"name": "demo", "mode": "test"}))
    scheduled = await tool.run_scheduled("demo", "job-1")

    assert store.get(manual.data["run_id"]).trigger == "manual"
    assert store.get(test.data["run_id"]).trigger == "test"
    fired = store.get(scheduled.data["run_id"])
    assert fired.trigger == "schedule"
    assert fired.task_id == "job-1"


_ONE_STEP = """name: demo
description: Demo flow
steps:
  - name: first
    skill: review-item
    instructions: Inspect one item.
    approval: never
"""


class ArtifactAgent(FakeAgent):
    def __init__(self, paths):
        super().__init__()
        self.paths = paths

    async def run(self, payload):
        self.payloads.append(payload)
        return AgentResult(output="Saved the drafts.", summary="Prepared drafts.", data={"artifacts": self.paths})


def _artifact_skills(tmp_path):
    skills = _skills(tmp_path)
    skill = skills.get("review-item")
    skills._skills[skill.name] = replace(
        skill,
        execution=replace(
            skill.execution,
            outputs={
                "type": "object",
                "properties": {"artifacts": {"type": "array", "items": {"type": "string"}}},
                "required": ["artifacts"],
            },
        ),
    )
    return skills


@pytest.mark.parametrize("trigger", ["manual", "test", "schedule"])
@pytest.mark.parametrize("invalid", ["missing", "empty", "directory", "typo"])
async def test_reported_artifacts_must_be_real_nonempty_files_before_completion(tmp_path, trigger, invalid):
    path = tmp_path / "fit.md"
    if invalid == "empty":
        path.touch()
    elif invalid == "directory":
        path.mkdir()
    elif invalid == "typo":
        path.write_text("Actual saved fit assessment.")
        path = tmp_path / "wrong-user-name" / "fit.md"
    agent = ArtifactAgent([str(path)])
    store = FlowRunStore(tmp_path / "runs.db")
    runner = FlowRunner(_flow(tmp_path, _ONE_STEP), FakeAgents(agent), _artifact_skills(tmp_path), store)
    run = await runner.run("demo", trigger=trigger, test_mode=trigger == "test")
    assert run.status == "paused" and run.current_step == 0 and run.outputs == []
    assert "reported missing or empty artifacts" in run.error and str(path) in run.error
    assert store.get(run.run_id).status == "paused"


async def test_artifact_failure_resumes_with_corrected_evidence_and_records_verified_files(tmp_path):
    target = tmp_path / "fit.md"
    target.write_text("Saved assessment.")
    agent = ArtifactAgent([str(tmp_path / "typo" / "fit.md")])
    runner = FlowRunner(
        _flow(tmp_path, _ONE_STEP), FakeAgents(agent), _artifact_skills(tmp_path), FlowRunStore(tmp_path / "runs.db")
    )
    paused = await runner.run("demo")
    assert paused.status == "paused"
    agent.paths = [str(target), str(target)]
    resumed = await runner.run("demo", run_id=paused.run_id)
    assert resumed.status == "completed" and resumed.run_id == paused.run_id
    assert resumed.outputs[0]["data"]["artifacts"] == [str(target)]
    assert "reported missing or empty artifacts" in agent.payloads[-1].prompt


async def test_relative_artifacts_resolve_in_the_granted_workspace_not_process_directory(tmp_path):
    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / "fit.md").write_text("Saved assessment.")
    runner = FlowRunner(
        _flow(tmp_path, _ONE_STEP),
        FakeAgents(ArtifactAgent(["fit.md"])),
        _artifact_skills(tmp_path),
        FlowRunStore(tmp_path / "runs.db"),
        workspace=str(workspace),
    )
    run = await runner.run("demo")
    assert run.status == "completed"
    assert run.outputs[0]["data"]["artifacts"] == [str(workspace / "fit.md")]


async def test_relative_artifacts_resolve_in_the_runs_folder_not_the_daemons(tmp_path, monkeypatch):
    """With no folder chosen, a step works in its run's own folder; a file where north runs is no evidence."""
    from utils.handoff import handoff_dir_for

    (tmp_path / "fit.md").write_text("An unrelated file in the process directory.")
    monkeypatch.chdir(tmp_path)
    runner = FlowRunner(
        _flow(tmp_path, _ONE_STEP),
        FakeAgents(ArtifactAgent(["fit.md"])),
        _artifact_skills(tmp_path),
        FlowRunStore(tmp_path / "runs.db"),
    )
    run = await runner.run("demo", task_id="job-1")
    assert run.status == "paused"
    assert f"{handoff_dir_for('job-1')}/fit.md" in run.error


async def test_artifact_objects_are_not_mistaken_for_local_file_paths(tmp_path):
    skills = _skills(tmp_path)
    skill = skills.get("review-item")
    skills._skills[skill.name] = replace(
        skill,
        execution=replace(
            skill.execution,
            outputs={
                "type": "object",
                "properties": {
                    "artifacts": {"type": "array", "items": {"type": "object"}},
                },
            },
        ),
    )
    runner = FlowRunner(
        _flow(tmp_path, _ONE_STEP),
        FakeAgents(ArtifactAgent([{"name": "review draft"}])),
        skills,
        FlowRunStore(tmp_path / "runs.db"),
    )
    run = await runner.run("demo")
    assert run.status == "completed" and run.outputs[0]["data"]["artifacts"] == []


async def test_an_agent_cannot_claim_its_run_was_scheduled(tmp_path):
    registry = _flow(
        tmp_path,
        """name: demo
description: Demo flow
steps:
  - name: first
    skill: review-item
    instructions: Inspect one item.
    approval: never
""",
    )
    store = FlowRunStore(tmp_path / "runs.db")
    tool = RunFlowTool(FlowRunner(registry, FakeAgents(FakeAgent()), _skills(tmp_path), store))

    out = await tool.run(ToolInput(params={"name": "demo", "trigger": "schedule"}))

    assert store.get(out.data["run_id"]).trigger == "manual"


async def test_runner_pauses_when_skill_output_breaks_its_contract(tmp_path):
    registry = _flow(
        tmp_path,
        """name: demo
description: Strict output
steps:
  - name: first
    skill: review-item
    instructions: Return the required evidence.
    approval: never
""",
    )
    skills = _skills(tmp_path)
    skill_file = tmp_path / "skills" / "review-item" / "SKILL.md"
    document = skill_file.read_text(encoding="utf-8").replace(
        "  outputs:\n    type: object\n    properties: {}\n    additionalProperties: true\n",
        "  outputs:\n    type: object\n    properties:\n      evidence: {type: string}\n"
        "    required: [evidence]\n    additionalProperties: false\n",
    )
    skill_file.write_text(document, encoding="utf-8")
    skills.reload()
    runner = FlowRunner(
        registry,
        FakeAgents(FakeAgent()),
        skills,
        FlowRunStore(tmp_path / "runs.db"),
    )

    run = await runner.run("demo")

    assert run.status == "paused"
    assert "output.evidence is required" in (run.error or "")


async def test_runner_parses_json_final_response_into_contract_output(tmp_path):
    class JsonAgent(FakeAgent):
        async def run(self, payload):
            self.payloads.append(payload)
            return AgentResult(
                output='{"evidence": "verified"}',
                summary="done",
                data={"evidence_counts": {}},
            )

    registry = _flow(
        tmp_path,
        """name: demo
description: Strict output
steps:
  - name: first
    skill: review-item
    instructions: Return the required evidence.
    approval: never
""",
    )
    skills = _skills(tmp_path)
    skill_file = tmp_path / "skills" / "review-item" / "SKILL.md"
    document = skill_file.read_text(encoding="utf-8").replace(
        "  outputs:\n    type: object\n    properties: {}\n    additionalProperties: true\n",
        "  outputs:\n    type: object\n    properties:\n      evidence: {type: string}\n"
        "    required: [evidence]\n    additionalProperties: false\n",
    )
    skill_file.write_text(document, encoding="utf-8")
    skills.reload()
    runner = FlowRunner(
        registry,
        FakeAgents(JsonAgent()),
        skills,
        FlowRunStore(tmp_path / "runs.db"),
    )

    run = await runner.run("demo")

    assert run.status == "completed"
    assert run.outputs[0]["data"]["result"] == {"evidence": "verified"}


_CLEANUP_FLOW = """name: demo
description: Housekeeping
steps:
  - name: clean-up
    action: task_context_cleanup
"""


def _builtin_flow(tmp_path, text: str):
    directory = tmp_path / "builtin" / "demo"
    directory.mkdir(parents=True)
    (directory / "FLOW.yaml").write_text(text, encoding="utf-8")
    return FlowRegistry(tmp_path / "builtin")


async def test_a_system_action_step_runs_the_registered_job_with_no_agent(tmp_path):
    agent = FakeAgent()
    store = FlowRunStore(tmp_path / "runs.db")
    runner = FlowRunner(_builtin_flow(tmp_path, _CLEANUP_FLOW), FakeAgents(agent), _skills(tmp_path), store)
    calls = []

    async def cleanup(_inputs: dict) -> str:
        calls.append("ran")
        return "removed 3 stale rows"

    runner.register_action("task_context_cleanup", cleanup)
    tool = RunFlowTool(runner)

    out = await tool.run_scheduled("demo", "job-1")

    assert out.success, out.error
    assert calls == ["ran"]
    assert agent.payloads == []
    run = store.get(out.data["run_id"])
    assert run.status == "completed" and run.trigger == "schedule"
    assert run.outputs[0]["data"]["summary"] == "removed 3 stale rows"
    assert run.outputs[0]["agent"] == "system"


async def test_a_system_action_with_a_run_input_that_has_no_value_still_stops(tmp_path):
    # No model reads an action step's inputs, so nothing can use a default or ask (issue #130).
    flow = _CLEANUP_FLOW + "    inputs:\n      message: ${inputs.message}\n"
    store = FlowRunStore(tmp_path / "runs.db")
    runner = FlowRunner(_builtin_flow(tmp_path, flow), FakeAgents(FakeAgent()), _skills(tmp_path), store)
    calls = []

    async def cleanup(inputs: dict) -> str:
        calls.append(inputs)
        return "done"

    runner.register_action("task_context_cleanup", cleanup)

    out = await RunFlowTool(runner).run_scheduled("demo", "job-1")

    assert not out.success
    run = store.get(out.data["run_id"])
    assert run.status == "paused"
    assert "Missing input reference ${inputs.message}" in run.error
    assert calls == []


async def test_a_system_action_that_is_not_registered_pauses_the_run_by_name(tmp_path):
    store = FlowRunStore(tmp_path / "runs.db")
    runner = FlowRunner(_builtin_flow(tmp_path, _CLEANUP_FLOW), FakeAgents(FakeAgent()), _skills(tmp_path), store)

    out = await RunFlowTool(runner).run_scheduled("demo", "job-1")

    assert not out.success
    assert "task_context_cleanup" in store.get(out.data["run_id"]).error


async def test_a_system_action_that_raises_pauses_the_run_with_its_message(tmp_path):
    store = FlowRunStore(tmp_path / "runs.db")
    runner = FlowRunner(_builtin_flow(tmp_path, _CLEANUP_FLOW), FakeAgents(FakeAgent()), _skills(tmp_path), store)

    async def broken(_inputs: dict) -> str:
        raise RuntimeError("database is locked")

    runner.register_action("task_context_cleanup", broken)

    out = await RunFlowTool(runner).run_scheduled("demo", "job-1")

    assert not out.success
    assert "database is locked" in store.get(out.data["run_id"]).error


class FlakyAgent(FakeAgent):
    """Answers every step, except that the step named *breaks* fails the first time it runs."""

    def __init__(self, breaks: str) -> None:
        super().__init__()
        self.breaks = breaks
        self.failed_once = False

    async def run(self, payload):
        if f"step '{self.breaks}'" in payload.prompt and not self.failed_once:
            self.failed_once = True
            self.payloads.append(payload)
            raise RuntimeError("no model could serve general")
        return await super().run(payload)


_THREE_STEPS = """name: demo
description: Demo flow
steps:
  - name: gather
    skill: review-item
    instructions: Gather.
    approval: never
  - name: draft
    skill: review-item
    instructions: Draft.
    approval: never
  - name: check
    skill: review-item
    instructions: Check.
    approval: never
"""


async def test_a_step_that_errors_pauses_the_run_there_with_earlier_outputs_kept(tmp_path):
    """#33: the work of finished steps is not lost to one step's error."""
    store = FlowRunStore(tmp_path / "runs.db")
    agent = FlakyAgent(breaks="draft")
    runner = FlowRunner(_flow(tmp_path, _THREE_STEPS), FakeAgents(agent), _skills(tmp_path), store)

    run = await runner.run("demo")

    assert (run.status, run.current_step) == ("paused", 1)
    assert [item["step"] for item in run.outputs] == ["gather"]
    assert "no model could serve general" in run.error


async def test_resuming_runs_only_the_step_that_stopped_and_what_follows(tmp_path):
    store = FlowRunStore(tmp_path / "runs.db")
    agent = FlakyAgent(breaks="draft")
    runner = FlowRunner(_flow(tmp_path, _THREE_STEPS), FakeAgents(agent), _skills(tmp_path), store)
    paused = await runner.run("demo")

    done = await runner.run("demo", run_id=paused.run_id)

    assert done.status == "completed"
    assert [item["step"] for item in done.outputs] == ["gather", "draft", "check"]
    prompts = [payload.prompt for payload in agent.payloads]
    assert sum("step 'gather'" in prompt for prompt in prompts) == 1, "a finished step is not run again"
    resumed = next(p for p in prompts[2:] if "step 'draft'" in p)
    assert "running again after it stopped with: Skill step 'draft' failed" in resumed
    assert "running again" not in next(p for p in prompts if "step 'check'" in p)


class _AttemptRecord:
    """The record of agent runs, as the flow runner reads it: one attempt per prompt, with N tool calls."""

    def __init__(self) -> None:
        self.attempts: list[tuple[str, int, datetime]] = []

    def add(self, prompt: str, calls: int, started_at: datetime | None = None) -> None:
        self.attempts.append((prompt, calls, started_at or datetime.now(UTC)))

    async def list_for_task(self, task_id: str):
        return [
            SimpleNamespace(run_id=str(index), prompt=prompt, started_at=started_at)
            for index, (prompt, _calls, started_at) in enumerate(self.attempts)
        ]

    async def list_events(self, run_id: str):
        return [{"event": "tool_called", "data": {"tool": "bash"}}] * self.attempts[int(run_id)][1]


async def test_a_step_whose_earlier_attempts_did_nothing_is_not_told_it_runs_again(tmp_path):
    """Told "running again" after attempts that got no model, a model took the work as half done and stopped."""
    store = FlowRunStore(tmp_path / "runs.db")
    agent = FlakyAgent(breaks="draft")
    record = _AttemptRecord()
    runner = FlowRunner(_flow(tmp_path, _THREE_STEPS), FakeAgents(agent), _skills(tmp_path), store, agent_runs=record)
    paused = await runner.run("demo")
    gather, draft = agent.payloads[0].prompt, agent.payloads[1].prompt
    # Another step's calls, and an attempt from before this run began, are not this step's work.
    record.add(gather, 5)
    record.add(draft, 0)
    record.add(draft, 4, started_at=datetime(2026, 1, 1, tzinfo=UTC))

    await runner.run("demo", run_id=paused.run_id)

    resumed = agent.payloads[2].prompt
    assert "step 'draft'" in resumed
    assert "running again" not in resumed


async def test_a_step_whose_earlier_attempts_made_tool_calls_is_told_how_many(tmp_path):
    store = FlowRunStore(tmp_path / "runs.db")
    agent = FlakyAgent(breaks="draft")
    record = _AttemptRecord()
    runner = FlowRunner(_flow(tmp_path, _THREE_STEPS), FakeAgents(agent), _skills(tmp_path), store, agent_runs=record)
    paused = await runner.run("demo")
    record.add(agent.payloads[1].prompt, 2)

    await runner.run("demo", run_id=paused.run_id)

    resumed = agent.payloads[2].prompt
    assert "running again after it stopped with: Skill step 'draft' failed" in resumed
    assert "Its earlier attempts made 2 tool calls. Check what it already did" in resumed


async def test_a_paused_scheduled_run_is_not_reported_as_a_success(tmp_path):
    """So the scheduled job is left needing you, rather than quietly done."""
    store = FlowRunStore(tmp_path / "runs.db")
    runner = FlowRunner(_flow(tmp_path, _THREE_STEPS), FakeAgents(FlakyAgent("draft")), _skills(tmp_path), store)

    out = await RunFlowTool(runner).run_scheduled("demo", "job-1")

    assert not out.success
    assert out.data["status"] == "paused"


class OutOfModelsAgent(FakeAgent):
    """Every model is cooling down until ``models_back`` is set."""

    def __init__(self) -> None:
        super().__init__()
        self.models_back = False

    async def run(self, payload):
        if not self.models_back:
            from inference.exceptions import AllModelsRateLimitedError

            self.payloads.append(payload)
            raise AllModelsRateLimitedError(
                "No model could serve general - 1 models / 1 endpoints: 1 cooling down (60s)"
            )
        return await super().run(payload)


def _waiting_runner(tmp_path):
    store = FlowRunStore(tmp_path / "runs.db")
    agent = OutOfModelsAgent()
    return FlowRunner(_flow(tmp_path, _THREE_STEPS), FakeAgents(agent), _skills(tmp_path), store), store, agent


async def test_a_missing_model_makes_the_run_wait_not_pause(tmp_path):
    """#34: no model is not an error to look at; the run waits for one."""
    runner, _, _ = _waiting_runner(tmp_path)

    run = await runner.run("demo")

    assert (run.status, run.current_step) == ("queued", 0)
    assert run.error.startswith("Waiting for a model: No model could serve general")


async def test_a_queued_run_starts_again_where_it_stopped_and_never_twice_at_once(tmp_path):
    """`start_again` is what the one queue calls for a flow run once a model is back.

    When it is called, and how long a run waits first, is the queue's
    (tests/unit/orchestrator/test_one_way_to_run.py): the runner has no wait loop of its own.
    """
    import asyncio

    runner, store, agent = _waiting_runner(tmp_path)
    run = await runner.run("demo")

    agent.models_back = True
    first = asyncio.create_task(runner.start_again(run.run_id))
    await asyncio.sleep(0)
    await runner.start_again(run.run_id)  # never started twice
    await first

    done = store.get(run.run_id)
    assert done.status == "completed"
    first_step = agent.payloads[0].prompt.splitlines()[0]
    assert sum(payload.prompt.startswith(first_step) for payload in agent.payloads) == 2
    assert "running again after it stopped with: Waiting for a model" in agent.payloads[1].prompt


class _AgentRuns:
    """What the record of agent runs says about a stopped step: whether its run kept a checkpoint."""

    def __init__(self, *, checkpoint: bool) -> None:
        self.checkpoint = checkpoint
        self.asked: list[tuple[str, str, str]] = []

    async def continuable_run(self, task_id: str, agent: str, prompt: str):
        self.asked.append((task_id, agent, prompt))
        return "run-1" if self.checkpoint else None

    async def list_for_task(self, task_id: str):
        """One earlier attempt at the step, which made a tool call: the step had begun its work."""
        header = "Execute flow 'demo', step 'gather'"
        return [SimpleNamespace(run_id="run-1", prompt=header, started_at=datetime.now(UTC))]

    async def list_events(self, run_id: str):
        return [{"event": "tool_called"}]


async def test_a_stopped_step_whose_agent_kept_a_checkpoint_goes_on_from_it(tmp_path):
    """The one resume rule (CODING_STYLE §15.5): the agent finds the run to continue by its prompt.

    So the step gets the prompt it had. A note that it runs again would make it a new run, which redid every read.
    """
    runner, store, agent = _waiting_runner(tmp_path)
    runner._agent_runs = _AgentRuns(checkpoint=True)
    run = await runner.run("demo")
    agent.models_back = True

    await runner.start_again(run.run_id)

    assert store.get(run.run_id).status == "completed"
    assert agent.payloads[1].prompt == agent.payloads[0].prompt
    assert runner._agent_runs.asked[0] == (f"flow:{run.run_id}", "north", agent.payloads[0].prompt)


async def test_a_stopped_step_with_no_checkpoint_runs_again_and_is_told_so(tmp_path):
    """The flow step's own policy where no run can continue: run the stopped step again, saying why."""
    runner, store, agent = _waiting_runner(tmp_path)
    runner._agent_runs = _AgentRuns(checkpoint=False)
    run = await runner.run("demo")
    agent.models_back = True

    await runner.start_again(run.run_id)

    assert store.get(run.run_id).status == "completed"
    assert agent.payloads[1].prompt.startswith(agent.payloads[0].prompt.splitlines()[0])
    assert "running again after it stopped with: Waiting for a model" in agent.payloads[1].prompt


async def test_a_schedule_firing_replaces_a_run_still_waiting_from_the_last_one(tmp_path):
    """The Oct 23 briefings waited a day, arrived on Oct 24, and kept Oct 24's from running."""
    runner, store, agent = _waiting_runner(tmp_path)
    tool = RunFlowTool(runner)
    first = await tool.run_scheduled("demo", "job-1")

    agent.models_back = True
    second = await tool.run_scheduled("demo", "job-2")

    assert first.success, "a waiting run resumes by itself, so its job is not left needing you"
    assert second.data["run_id"] != first.data["run_id"]
    assert second.data["status"] == "completed"
    replaced = store.get(first.data["run_id"])
    assert replaced.status == "cancelled"
    assert replaced.error.startswith("Replaced by a newer run while it waited: Waiting for a model")


async def test_a_run_still_missing_its_model_waits_in_the_replaced_ones_place(tmp_path):
    runner, store, _ = _waiting_runner(tmp_path)
    tool = RunFlowTool(runner)
    await tool.run_scheduled("demo", "job-1")

    second = await tool.run_scheduled("demo", "job-2")

    assert [run.run_id for run in store.list_runs("demo") if run.status == "queued"] == [second.data["run_id"]]


async def test_a_waiting_test_run_is_not_replaced_by_a_schedule(tmp_path):
    """A test run is evidence for activation, not the schedule's work."""
    runner, store, _ = _waiting_runner(tmp_path)
    test_run = await runner.run("demo", test_mode=True)

    await RunFlowTool(runner).run_scheduled("demo", "job-1")

    assert store.get(test_run.run_id).status == "queued"


async def test_a_firing_that_comes_back_continues_its_own_run(tmp_path):
    """A job comes back after north stopped: starting over repeated done steps and left the old run for good."""
    runner, store, agent = _waiting_runner(tmp_path)
    tool = RunFlowTool(runner)
    first = await tool.run_scheduled("demo", "job-1")

    agent.models_back = True
    again = await tool.run_scheduled("demo", "job-1")

    assert again.data["run_id"] == first.data["run_id"]
    assert again.data["status"] == "completed"
    assert len(store.list_runs("demo")) == 1


async def test_a_firing_whose_run_finished_does_not_run_again(tmp_path):
    runner, _, agent = _waiting_runner(tmp_path)
    agent.models_back = True
    tool = RunFlowTool(runner)
    first = await tool.run_scheduled("demo", "job-1")
    calls = len(agent.payloads)

    again = await tool.run_scheduled("demo", "job-1")

    assert again.success and again.data["run_id"] == first.data["run_id"]
    assert len(agent.payloads) == calls


def _stopped_by_schedule(store: FlowRunStore, run_id: str) -> None:
    store.create(run_id=run_id, flow_name="demo", task_id=f"task-{run_id}", trigger="schedule")
    store.update(run_id, status="paused", current_step=0, outputs=[], error="stopped")


async def test_stopped_scheduled_runs_and_their_cards_do_not_pile_up(tmp_path):
    """Nov 18 to 21: each night's failed check left its own card, and five waited at once."""
    runner, store, _ = _waiting_runner(tmp_path)
    _stopped_by_schedule(store, "unasked")
    _stopped_by_schedule(store, "asked")
    withdrawn: list[str] = []
    runner._interaction = SimpleNamespace(withdraw=lambda task_id, source: withdrawn.append(task_id))

    replaced = await runner.replace_waiting("demo")

    assert sorted(run.run_id for run in replaced) == ["asked", "unasked"]
    assert sorted(withdrawn) == ["task-asked", "task-unasked"], "their cards go with them"
    assert store.get("asked").error.startswith("Replaced by a newer run")


async def test_a_run_that_stops_again_says_how_many_runs_in_a_row_stopped(tmp_path):
    """The newer run's card stands for the ones it replaced, so it says how long this has gone on."""
    from approval.interaction import UserInteraction
    from approval.store import ApprovalStore

    runner, store, _ = _waiting_runner(tmp_path)
    runner._interaction = UserInteraction(ApprovalStore())
    _stopped_by_schedule(store, "first")
    await runner.replace_waiting("demo")
    _stopped_by_schedule(store, "second")
    await runner.replace_waiting("demo")
    _stopped_by_schedule(store, "third")

    await runner._deliver(store.get("third"))

    [card] = runner._interaction._store.pending()
    assert card.message.startswith("This flow stopped 3 scheduled runs in a row, since ")


async def test_a_run_after_a_finished_one_does_not_count_older_stops(tmp_path):
    runner, store, _ = _waiting_runner(tmp_path)
    _stopped_by_schedule(store, "old")
    store.update("old", status="cancelled", current_step=0, outputs=[], error="Replaced by a newer run while it waited")
    store.create(run_id="done", flow_name="demo", task_id="task-done", trigger="schedule")
    store.update("done", status="completed", current_step=1, outputs=[], error="")
    _stopped_by_schedule(store, "now")

    assert runner._repeat_note(store.get("now")) == ""


async def test_old_stopped_runs_are_cleared_and_you_are_told(tmp_path):
    from datetime import timedelta
    from unittest.mock import AsyncMock, MagicMock

    runner, store, _ = _waiting_runner(tmp_path)
    runner._interaction = MagicMock(deliver=AsyncMock())
    _stopped_by_schedule(store, "stopped")

    assert await runner.discard_old_stopped(localnow() - timedelta(days=14)) == 0
    assert store.get("stopped").status == "paused", "too recent to clear"

    assert await runner.discard_old_stopped(localnow() + timedelta(days=1)) == 1
    assert store.get("stopped").status == "cancelled"
    assert "demo" in runner._interaction.deliver.await_args.kwargs["message"]


async def test_every_paused_run_has_its_card_the_ones_a_shutdown_cut_off_too(tmp_path):
    """The Flows page said the outreach run needed you, and no card was in the attention panel (2026-11-18).

    A run cut off by a restart was paused with no card; only a run that stopped on an error got one.
    """
    from approval.interaction import UserInteraction
    from approval.store import ApprovalStore
    from tools.universal.flow_runner import STOPPED_RUN_SOURCE

    runner, store, _ = _waiting_runner(tmp_path)
    cards = ApprovalStore()
    runner._interaction = UserInteraction(cards)
    store.create(run_id="cut", flow_name="demo", task_id="task-cut", trigger="schedule")
    store.update("cut", status="running", current_step=0, outputs=[], error="")
    _stopped_by_schedule(store, "asked")
    await runner._interaction.report(
        task_id="task-asked", agent="flow", source=STOPPED_RUN_SOURCE, title="demo stopped", message="stopped",
        options=["Resume", "Discard"], rejecting=["Discard"],
    )  # fmt: skip
    # What the restart rule does with a run that cannot go on by itself (orchestrator/reconcile.py).
    why = "North stopped during this step, too long ago to go on unasked."
    store.update("cut", status="paused", current_step=0, outputs=[], error=why)

    assert await runner.ask_about_unasked_stops() == 1
    assert await runner.ask_about_unasked_stops() == 0  # each run is asked about once
    [cut] = [card for card in cards.pending() if card.task_id == "task-cut"]
    assert cut.source == STOPPED_RUN_SOURCE and cut.options == ["Resume", "Discard"]
    assert "North stopped during this step" in cut.message


async def test_background_lists_what_ran_while_you_were_away(tmp_path):
    """The dashboard's Background tile: the last day's runs, each with its own status and saved file."""
    from datetime import timedelta

    runner, store, _ = _waiting_runner(tmp_path)  # its "demo" flow is one north ships
    briefing = tmp_path / "2026-11-18.md"
    briefing.write_text("# Briefing\n")
    saved = [{"step": "s", "data": {"result": {"file": str(briefing)}}}]
    store.create(run_id="mine", flow_name="daily-news-briefing", task_id="t1", trigger="schedule")
    store.update("mine", status="completed", current_step=1, outputs=saved, error="")
    store.create(run_id="stopped", flow_name="daily-research-briefing", task_id="t2", trigger="schedule")
    store.update("stopped", status="paused", current_step=0, outputs=[], error="it stopped")
    store.create(run_id="cleanup", flow_name="demo", task_id="t3", trigger="schedule")
    store.update("cleanup", status="completed", current_step=1, outputs=[], error="")  # north's, nothing made
    store.create(run_id="trial", flow_name="daily-news-briefing", task_id="t4", trigger="manual", test_mode=True)

    rows = runner.background(localnow() - timedelta(days=1))

    assert [row["run_id"] for row in rows] == ["stopped", "mine"]
    assert rows[1]["file"] == str(briefing) and rows[0]["error"] == "it stopped"
    assert runner.background(localnow() + timedelta(minutes=1)) == []  # nothing since


class GatedAgent(OutOfModelsAgent):
    """Once models are back, each call waits at ``gate``, so a test can act while a step runs."""

    def __init__(self) -> None:
        super().__init__()
        import asyncio

        self.gate = asyncio.Event()

    async def run(self, payload):
        if self.models_back:
            await self.gate.wait()
        return await super().run(payload)


async def _resumed_by_hand(tmp_path):
    """A waiting run that you resumed on the Flows page, caught while its step runs."""
    import asyncio

    store = FlowRunStore(tmp_path / "runs.db")
    agent = GatedAgent()
    runner = FlowRunner(_flow(tmp_path, _THREE_STEPS), FakeAgents(agent), _skills(tmp_path), store)
    waiting = await runner.run("demo", trigger="schedule")
    agent.models_back = True
    resumed = asyncio.create_task(runner.run("demo", run_id=waiting.run_id, trigger="schedule"))
    await asyncio.sleep(0)
    return runner, store, agent, waiting.run_id, resumed


async def test_a_run_resumed_by_hand_is_not_replaced_when_its_schedule_fires(tmp_path):
    """It read "waiting" while it ran, so the firing cancelled it and ran its step again."""
    import asyncio

    runner, store, agent, run_id, resumed = await _resumed_by_hand(tmp_path)
    assert store.get(run_id).status == "running"

    firing = asyncio.create_task(RunFlowTool(runner).run_scheduled("demo", "job-2"))
    await asyncio.sleep(0)
    agent.gate.set()
    await asyncio.gather(resumed, firing)

    assert store.get(run_id).status == "completed"


async def test_the_queue_does_not_start_a_run_already_running_again(tmp_path):
    runner, _, agent, run_id, resumed = await _resumed_by_hand(tmp_path)
    calls = len(agent.payloads)

    await runner.start_again(run_id)

    assert len(agent.payloads) == calls
    agent.gate.set()
    await resumed


async def test_a_waiting_run_being_tried_again_is_left_to_finish(tmp_path):
    import asyncio

    runner, store, agent = _waiting_runner(tmp_path)
    run = await runner.run("demo")
    agent.models_back = True
    retry = asyncio.create_task(runner.start_again(run.run_id))  # the queue starts it again
    await asyncio.sleep(0)

    await RunFlowTool(runner).run_scheduled("demo", "job-1")
    await retry

    assert store.get(run.run_id).status == "completed"


# ── A scheduled run brings its result to the user ────────────────────────────


class RecordingInteraction:
    def __init__(self) -> None:
        self.delivered: list[dict] = []

    async def deliver(self, **notice) -> None:
        self.delivered.append(notice)


class BriefingAgent(FakeAgent):
    """Writes a briefing and names the file it wrote, as a briefing skill does."""

    def __init__(self, folder, *, fail: bool = False) -> None:
        super().__init__()
        self._folder = folder
        self._fail = fail

    async def run(self, payload):
        if self._fail:
            raise RuntimeError("the search tool broke")
        path = self._folder / "2026-10-07.md"
        path.write_text("# Reading list\n\n- PWM: Personalized World Models (arXiv:2610.04920)\n", encoding="utf-8")
        return AgentResult(output="{}", summary="{}", data={"file": str(path)}, tools_used=["write_file"])


_ONE_STEP = """name: demo
description: Demo flow
steps:
  - name: brief
    skill: review-item
    instructions: Compile the briefing.
    approval: never
"""


async def test_a_scheduled_run_sends_the_user_what_it_wrote(tmp_path):
    interaction = RecordingInteraction()
    runner = FlowRunner(
        _users_flow(tmp_path, _ONE_STEP),
        FakeAgents(BriefingAgent(tmp_path)),
        _skills(tmp_path),
        FlowRunStore(tmp_path / "runs.db"),
        interaction,
    )

    run = await runner.run("demo", trigger="schedule")

    assert run.status == "completed"
    [card] = interaction.delivered
    assert card["title"] == "demo is ready"
    assert "PWM: Personalized World Models" in card["message"]
    assert str(tmp_path / "2026-10-07.md") in card["message"]


class JsonAnsweringAgent(FakeAgent):
    """Writes the briefing and answers with the JSON naming it, as the user's news briefing skill did."""

    def __init__(self, path) -> None:
        super().__init__()
        self._path = path

    async def run(self, payload):
        if self._path.parent.exists():
            self._path.write_text("# News\n\n- Markets rose.\n", encoding="utf-8")
        answer = json.dumps({"artifacts": [str(self._path)]})
        return AgentResult(output=answer, summary=answer, tools_used=["write_file"])


@pytest.mark.parametrize("written", [True, False])
async def test_a_step_that_answers_with_the_json_naming_its_file_delivers_the_file_not_the_json(tmp_path, written):
    """The dashboard showed the news briefing as {"artifacts": ["/Users/…/2026-11-06.md"]}."""
    path = (tmp_path if written else tmp_path / "gone") / "2026-11-06.md"
    interaction = RecordingInteraction()
    runner = FlowRunner(
        _users_flow(tmp_path, _ONE_STEP),
        FakeAgents(JsonAnsweringAgent(path)),
        _skills(tmp_path),
        FlowRunStore(tmp_path / "runs.db"),
        interaction,
    )

    await runner.run("demo", trigger="schedule")

    [card] = interaction.delivered
    assert "artifacts" not in card["message"] and f"_Saved at {path}_" in card["message"]
    assert ("Markets rose." in card["message"]) is written
    if not written:
        assert card["message"].startswith("Finished, and saved 2026-11-06.md.")


class AllowEverything:
    """A policy that would approve any card it was asked about: an autonomous mode at its most permissive."""

    async def rule(self, action, task_id=None):
        from approval.policy import Ruling, Verdict

        return Ruling(Verdict.ALLOW, "allow everything")

    async def answer(self, card):
        return None


def _stopping_runner(tmp_path):
    """A scheduled run that stops on its first try, with the real approval layer and its continuations."""
    from approval.continuation import CardContinuations
    from approval.interaction import UserInteraction
    from approval.store import ApprovalStore
    from tools.universal.flow_runner import STOPPED_RUN_SOURCE

    continuations = CardContinuations()
    approvals = ApprovalStore(continuations=continuations)
    agent = BriefingAgent(tmp_path, fail=True)
    store = FlowRunStore(tmp_path / "runs.db")
    runner = FlowRunner(
        _flow(tmp_path, _ONE_STEP),
        FakeAgents(agent),
        _skills(tmp_path),
        store,
        UserInteraction(approvals, policy=AllowEverything()),
    )
    continuations.register(STOPPED_RUN_SOURCE, runner.decide_stopped_run)
    return runner, store, approvals, continuations, agent


async def test_a_scheduled_run_that_stops_leaves_a_card_that_waits_for_you(tmp_path):
    """Four failed nightly checks each sent one "no rush" message and were never mentioned again."""
    runner, _, approvals, _, _ = _stopping_runner(tmp_path)

    run = await runner.run("demo", task_id="job1", trigger="schedule")

    assert run.status == "paused"
    [card] = approvals.pending()  # a policy that approves everything did not answer it for you
    assert card.title == "demo stopped" and "the search tool broke" in card.message
    assert card.options == ["Resume", "Discard"] and card.blocking and card.task_id == "job1"
    assert card.outlives_task, "the run's task has ended; the card is how you resume it"


async def test_choosing_resume_on_the_card_runs_the_stopped_step_again(tmp_path):
    runner, store, approvals, continuations, agent = _stopping_runner(tmp_path)
    run = await runner.run("demo", task_id="job1", trigger="schedule")
    [card] = approvals.pending()
    agent._fail = False  # the cause is fixed

    approvals.resolve(card.id, ApprovalDecision.APPROVED, chosen_option="Resume")
    await continuations.drain()

    assert store.get(run.run_id).status == "completed"
    assert approvals.pending() == []


async def test_choosing_discard_on_the_card_ends_the_run(tmp_path):
    runner, store, approvals, continuations, _ = _stopping_runner(tmp_path)
    run = await runner.run("demo", task_id="job1", trigger="schedule")
    [card] = approvals.pending()

    approvals.resolve(card.id, ApprovalDecision.APPROVED, chosen_option="Discard")
    await continuations.drain()

    assert store.get(run.run_id).status == "cancelled"


async def test_a_run_handled_on_the_flows_page_closes_its_card(tmp_path):
    runner, store, approvals, continuations, agent = _stopping_runner(tmp_path)
    first = await runner.run("demo", task_id="job1", trigger="schedule")
    second = await runner.run("demo", task_id="job2", trigger="schedule")
    agent._fail = False

    await runner.run("demo", run_id=first.run_id, task_id="job1", trigger="schedule")  # Resume on the page
    await runner.discard(second.run_id)  # Discard on the page
    await continuations.drain()

    assert approvals.pending() == []
    assert store.get(first.run_id).status == "completed"
    assert store.get(second.run_id).status == "cancelled"


async def test_a_run_started_by_hand_is_not_announced(tmp_path):
    """Someone who started it is watching it; only a schedule runs while nobody is."""
    interaction = RecordingInteraction()
    runner = FlowRunner(
        _flow(tmp_path, _ONE_STEP),
        FakeAgents(BriefingAgent(tmp_path)),
        _skills(tmp_path),
        FlowRunStore(tmp_path / "runs.db"),
        interaction,
    )

    await runner.run("demo", trigger="manual")
    await runner.run("demo", trigger="schedule", test_mode=True)

    assert interaction.delivered == []


class SavingAgent(FakeAgent):
    """Reports a saved file; saves it only from the attempt numbered *saves_on*."""

    def __init__(self, path, saves_on: int | None) -> None:
        super().__init__()
        self.path = path
        self.saves_on = saves_on

    async def run(self, payload):
        self.payloads.append(payload)
        if self.saves_on is not None and len(self.payloads) >= self.saves_on:
            self.path.write_text("# Briefing\n", encoding="utf-8")
        return AgentResult(output="", summary="briefing", data={"file": str(self.path)}, tools_used=["write_file"])


def _checked_skill(skills: SkillRegistry) -> SkillRegistry:
    from skills.checks import CheckSpec

    skill = skills.get("review-item")
    skills._skills[skill.name] = replace(
        skill, execution=replace(skill.execution, checks=(CheckSpec("saved_file", {"field": "file"}),))
    )
    return skills


_ONE_STEP = """name: demo
description: One briefing
steps:
  - name: brief
    skill: review-item
    approval: never
"""


async def test_a_step_that_fails_its_checks_is_told_what_failed_and_fixes_it(tmp_path):
    """The research briefing said "completed" with a made-up title in it; now the check decides."""
    agent = SavingAgent(tmp_path / "2026-10-17.md", saves_on=2)
    runner = FlowRunner(
        _flow(tmp_path, _ONE_STEP),
        FakeAgents(agent),
        _checked_skill(_skills(tmp_path)),
        FlowRunStore(tmp_path / "r.db"),
    )

    run = await runner.run("demo")

    assert run.status == "completed"
    assert len(agent.payloads) == 2
    assert "failed these checks" not in agent.payloads[0].prompt
    assert f"- the file at {tmp_path / '2026-10-17.md'} was not saved, or is empty" in agent.payloads[1].prompt


async def test_a_step_that_runs_again_says_why_so_the_task_page_can_show_it(tmp_path):
    """The second run of a step looked like the same work done twice: nothing said its checks had failed."""
    rows = []

    async def note(row):
        rows.append(row)

    runner = FlowRunner(
        _flow(tmp_path, _ONE_STEP),
        FakeAgents(SavingAgent(tmp_path / "2026-10-17.md", saves_on=2)),
        _checked_skill(_skills(tmp_path)),
        FlowRunStore(tmp_path / "r.db"),
        lifecycle=SimpleNamespace(note=note, run_agent_step=lambda agent, payload: agent.run(payload)),
    )

    # A step of task t1: the row is the flow's own note, written to that task through the one journal.
    assert (await runner.run("demo", task_id="t1")).status == "completed"
    [row] = rows
    assert (row.task_id, row.action, row.input, row.source.value) == ("t1", "step_checks_failed", "brief", "flow")
    assert row.output == (
        "brief failed 1 check, so it runs again:\n"
        f"- the file at {tmp_path / '2026-10-17.md'} was not saved, or is empty"
    )


async def test_a_record_that_fails_does_not_stop_the_step(tmp_path):
    async def note(row):
        raise RuntimeError("ledger is gone")

    runner = FlowRunner(
        _flow(tmp_path, _ONE_STEP),
        FakeAgents(SavingAgent(tmp_path / "2026-10-17.md", saves_on=2)),
        _checked_skill(_skills(tmp_path)),
        FlowRunStore(tmp_path / "r.db"),
        lifecycle=SimpleNamespace(note=note, run_agent_step=lambda agent, payload: agent.run(payload)),
    )

    assert (await runner.run("demo", task_id="t1")).status == "completed"


async def test_a_step_that_fails_its_checks_twice_stops_with_the_reason(tmp_path):
    agent = SavingAgent(tmp_path / "2026-10-17.md", saves_on=None)
    runner = FlowRunner(
        _flow(tmp_path, _ONE_STEP),
        FakeAgents(agent),
        _checked_skill(_skills(tmp_path)),
        FlowRunStore(tmp_path / "r.db"),
    )

    run = await runner.run("demo")

    assert run.status == "paused"
    assert len(agent.payloads) == 2
    assert (
        run.error
        == f"Skill step 'brief' failed its checks: the file at {tmp_path / '2026-10-17.md'} was not saved, or is empty"
    )


class ProseAgent(FakeAgent):
    """Saves the file and ends in prose, without the JSON the output names; from attempt *reports_on*, with it."""

    def __init__(self, path, reports_on: int | None) -> None:
        super().__init__()
        self.path = path
        self.reports_on = reports_on

    async def run(self, payload):
        self.payloads.append(payload)
        self.path.write_text("# Briefing\n", encoding="utf-8")
        if self.reports_on is not None and len(self.payloads) >= self.reports_on:
            return AgentResult(output=json.dumps({"file": str(self.path)}), summary="saved", tools_used=["write_file"])
        return AgentResult(output="Here is today's briefing.", summary="briefing", tools_used=["write_file"])


def _file_contract(skills: SkillRegistry) -> SkillRegistry:
    skill = skills.get("review-item")
    outputs = {"type": "object", "properties": {"file": {"type": "string"}}, "required": ["file"]}
    skills._skills[skill.name] = replace(skill, execution=replace(skill.execution, outputs=outputs))
    return skills


async def test_a_step_that_ends_without_its_output_is_asked_once_more(tmp_path):
    """The research briefing saved its file, ended in prose, and the run stopped (2026-11-18)."""
    agent = ProseAgent(tmp_path / "2026-11-18.md", reports_on=2)
    runner = FlowRunner(
        _flow(tmp_path, _ONE_STEP),
        FakeAgents(agent),
        _file_contract(_skills(tmp_path)),
        FlowRunStore(tmp_path / "r.db"),
    )

    run = await runner.run("demo")

    assert run.status == "completed"
    assert len(agent.payloads) == 2
    assert "your final answer did not give the step's output: output.file is required" in agent.payloads[1].prompt
    assert "do not redo it" in agent.payloads[1].prompt


async def test_a_step_that_twice_ends_without_its_output_says_so_in_plain_words(tmp_path):
    agent = ProseAgent(tmp_path / "2026-11-18.md", reports_on=None)
    runner = FlowRunner(
        _flow(tmp_path, _ONE_STEP),
        FakeAgents(agent),
        _file_contract(_skills(tmp_path)),
        FlowRunStore(tmp_path / "r.db"),
    )

    run = await runner.run("demo")

    assert run.status == "paused" and len(agent.payloads) == 2
    assert run.error.startswith("Step 'brief' ran, but twice did not report its result in the form the flow needs")
    assert "output contract" not in run.error and "Its work may be saved already: look in" in run.error


async def test_a_run_stopped_while_it_ran_is_recorded_as_cancelled(tmp_path):
    """Cancelling a scheduled job stops its run's step; the run then reads cancelled, not running."""
    registry = _flow(
        tmp_path,
        """name: demo
description: One slow step
steps:
  - name: first
    skill: review-item
    approval: never
""",
    )
    started = asyncio.Event()

    class SlowAgent(FakeAgent):
        async def run(self, payload):
            started.set()
            await asyncio.sleep(30)

    store = FlowRunStore(tmp_path / "runs.db")
    runner = FlowRunner(registry, FakeAgents(SlowAgent()), _skills(tmp_path), store)
    running = asyncio.create_task(runner.run("demo", task_id="job1", trigger="schedule"))
    await asyncio.wait_for(started.wait(), 5)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert store.latest_for_task("job1").status == "running"  # stopping it wrote nothing

    await runner.cancel_running("job1")

    run = store.latest_for_task("job1")
    assert run.status == "cancelled"
    assert run.error == "Cancelled while it ran."


# ── A scheduled run that waits on your answer (issue #133) ───────────────────
#
# A step that asks you a question waits in the card, and the card never expires. The run read
# "running", so the next day's run left it and asked the same question on a second card.


class AskingAgent(FakeAgent):
    """Its step asks you a question on a card and waits for the answer."""

    def __init__(self, interaction) -> None:
        super().__init__()
        self._interaction = interaction

    async def run(self, payload):
        from approval.interaction import CardEvent
        from approval.models import Card, CardType

        card = Card.new(
            type=CardType.QUESTION,
            agent=self.name,
            title="North - Question",
            message="Which topics do you want?",
            task_id=payload.task_id,
        )
        await self._interaction.ask_person(card, event=CardEvent.QUESTION)
        return await super().run(payload)


class Jobs:
    """The scheduled jobs that run a flow, as the job processor holds them: it stops one by its id."""

    def __init__(self, runner_tool: RunFlowTool, interaction) -> None:
        self._tool = runner_tool
        self._interaction = interaction
        self.live: dict[str, asyncio.Task] = {}
        self.stopped: list[str] = []

    async def stop(self, job_id: str) -> None:
        await asyncio.sleep(0)  # the processor writes the job's row first, so it yields before the stop
        self.stopped.append(job_id)
        self.live[job_id].cancel()

    async def fire(self, job_id: str) -> None:
        """A schedule fires: the job runs the flow, up to the question its step asks."""
        self.live[job_id] = asyncio.create_task(self._tool.run_scheduled("demo", job_id))
        await _until(lambda: self._interaction.blocked_on_you(job_id))

    async def end(self) -> None:
        for job in self.live.values():
            job.cancel()
        await asyncio.gather(*self.live.values(), return_exceptions=True)


async def _until(condition) -> None:
    async def poll() -> None:
        while not condition():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), 5)


def _asking_runner(tmp_path, *, agent=None):
    from approval.interaction import UserInteraction
    from approval.store import ApprovalStore

    interaction = UserInteraction(ApprovalStore())
    store = FlowRunStore(tmp_path / "runs.db")
    runner = FlowRunner(
        _flow(tmp_path, _THREE_STEPS),
        FakeAgents(agent or AskingAgent(interaction)),
        _skills(tmp_path),
        store,
        interaction,
    )
    jobs = Jobs(RunFlowTool(runner), interaction)
    runner._stop_job = jobs.stop
    return runner, store, interaction, jobs


async def test_a_schedule_firing_replaces_a_run_that_waits_on_your_answer(tmp_path):
    runner, store, interaction, jobs = _asking_runner(tmp_path)
    await jobs.fire("job-1")

    await jobs.fire("job-2")

    assert [card.task_id for card in interaction._store.pending()] == ["job-2"], "one question waits, the newest"
    assert jobs.stopped == ["job-1"]
    with pytest.raises(asyncio.CancelledError):
        await jobs.live["job-1"]
    replaced = store.latest_for_task("job-1")
    assert replaced.status == "cancelled"
    assert replaced.error == "Replaced by a newer run while it waited for your answer."
    assert store.latest_for_task("job-2").status == "running"
    await jobs.end()


async def test_the_stop_of_a_replaced_run_does_not_record_it_as_cancelled_by_you(tmp_path):
    """The job's stop reaches `cancel_running`, as a cancel of yours does: the reason must stay."""
    runner, store, _, jobs = _asking_runner(tmp_path)
    await jobs.fire("job-1")
    await jobs.fire("job-2")

    assert await runner.cancel_running("job-1") is None

    assert store.latest_for_task("job-1").error.startswith("Replaced by a newer run")
    await jobs.end()


async def test_a_run_that_works_is_not_replaced(tmp_path):
    """Only a run that waits on you is replaced. A long run that still works keeps its work."""
    started = asyncio.Event()

    class SlowAgent(FakeAgent):
        async def run(self, payload):
            started.set()
            await asyncio.sleep(30)

    runner, store, _, jobs = _asking_runner(tmp_path, agent=SlowAgent())
    jobs.live["job-1"] = asyncio.create_task(runner.run("demo", task_id="job-1", trigger="schedule"))
    await asyncio.wait_for(started.wait(), 5)

    assert await runner.replace_asking("demo") == []

    assert store.latest_for_task("job-1").status == "running" and jobs.stopped == []
    await jobs.end()


@pytest.mark.parametrize(
    "start",
    [
        {"trigger": "schedule", "test_mode": True},  # evidence for activation, not the schedule's work
        {"trigger": ""},  # you started it: it is not the schedule's to end
    ],
    ids=["a test run", "a run you started"],
)
async def test_a_run_the_schedule_did_not_start_keeps_its_question(tmp_path, start):
    runner, store, interaction, jobs = _asking_runner(tmp_path)
    jobs.live["job-1"] = asyncio.create_task(runner.run("demo", task_id="job-1", **start))
    await _until(lambda: interaction.blocked_on_you("job-1"))

    assert await runner.replace_asking("demo") == []

    assert [card.task_id for card in interaction._store.pending()] == ["job-1"]
    await jobs.end()


async def test_a_firing_that_comes_back_does_not_replace_its_own_run(tmp_path):
    runner, _, interaction, jobs = _asking_runner(tmp_path)
    await jobs.fire("job-1")
    own = runner.run_of_firing("job-1")

    assert await runner.replace_asking("demo", keeping=own.run_id) == []

    assert interaction.blocked_on_you("job-1")
    await jobs.end()


async def test_a_runner_that_cannot_stop_a_job_replaces_no_run_that_waits_on_you(tmp_path):
    """Its card closed with the job still alive, the step would wake and continue with no answer."""
    runner, _, interaction, jobs = _asking_runner(tmp_path)
    runner._stop_job = None
    await jobs.fire("job-1")

    assert await runner.replace_asking("demo") == []

    assert interaction.blocked_on_you("job-1")
    await jobs.end()


async def test_a_schedule_firing_replaces_a_run_that_waits_for_the_approval_model(tmp_path):
    """Issue #131: with no model for Autonomous, each day's run would wait, and all would act at one time."""
    from approval.interaction import UserInteraction
    from approval.model_wait import ModelWait
    from approval.policy import Action, ActionKind, ApprovalPolicy
    from approval.store import ApprovalStore
    from approval.unattended import UnattendedPolicy
    from config.approval_mode import ApprovalMode
    from inference.exceptions import AllModelsRateLimitedError

    class NoModel:
        async def rule(self, action, session=None):
            raise AllModelsRateLimitedError("No model could serve approval_decider")

    policy = ApprovalPolicy(
        mode_provider=lambda: ApprovalMode.AUTONOMOUS,
        unattended=UnattendedPolicy(),
        decider=NoModel(),
        model_wait=ModelWait(retry_seconds=0.01),
    )
    interaction = UserInteraction(ApprovalStore(), policy=policy)

    class SendingAgent(FakeAgent):
        """Its step takes an action that the approval model must rule on."""

        async def run(self, payload):
            send = Action(agent=self.name, kind=ActionKind.SHELL_COMMAND, summary="send the mail", command="send")
            await policy.rule(send, payload.task_id)
            return await super().run(payload)

    runner, store, _, jobs = _asking_runner(tmp_path, agent=SendingAgent())
    runner._interaction = interaction
    jobs.live["job-1"] = asyncio.create_task(runner.run("demo", task_id="job-1", trigger="schedule"))
    await _until(lambda: "job-1" in interaction.tasks_waiting_for_model())

    (replaced,) = await runner.replace_asking("demo")

    assert replaced.status == "cancelled"
    assert replaced.error == "Replaced by a newer run while it waited for the approval model."
    assert jobs.stopped == ["job-1"]
    await asyncio.gather(*jobs.live.values(), return_exceptions=True)
    assert interaction.tasks_waiting_for_model() == frozenset()


async def test_a_run_you_cancel_while_it_waits_on_your_answer_takes_its_card_with_it(tmp_path):
    """The card stayed after the cancel. It still counted as waiting on you, and an answer did nothing."""
    runner, store, interaction, jobs = _asking_runner(tmp_path)
    await jobs.fire("job-1")
    await jobs.end()

    await runner.cancel_running("job-1")

    assert interaction._store.pending() == []
    assert store.latest_for_task("job-1").error == "Cancelled while it ran."
