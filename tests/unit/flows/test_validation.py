"""Tests for server-enforced Flow -> Skill -> Tool contracts."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

from flows.models import Flow, FlowStep
from flows.validation import missing_inputs_error, needed_inputs, schedulable_flow_error, validate_flow_capabilities
from skills.models import Skill, SkillExecution


class _Registry:
    def __init__(self, values):
        self.values = values

    @property
    def north(self):
        return self.get("north")

    def get(self, name):
        if name not in self.values:
            raise KeyError(name)
        return self.values[name]


def _flow(tmp_path, *, inputs=None, approval="never", skill="strict"):
    return Flow(
        name="demo",
        description="Validate one step",
        directory=tmp_path,
        steps=(
            FlowStep(
                name="one",
                skill=skill,
                instructions="Execute the contract.",
                inputs=inputs or {},
                approval=approval,
            ),
        ),
    )


def _skill(tmp_path, *, execution=None):
    return Skill(
        name="strict",
        description="Use when validating a contract.",
        body="1. Validate it.",
        directory=tmp_path,
        domains=frozenset({"general"}),
        execution=execution,
    )


def test_validation_accepts_advisory_skill(tmp_path):
    """A skill with no execution contract (advisory: description and body
    only, no agent/tools/inputs) is a valid instruction source for a step -
    it runs through the general agent under the same safe mutation gate as
    inline instructions, just without a declared tool/IO contract to check."""
    report = validate_flow_capabilities(
        _flow(tmp_path),
        skill_registry=_Registry({"strict": _skill(tmp_path)}),
    )

    assert report.valid


def test_candidate_skills_require_explicit_test_validation_and_matching_domain(tmp_path):
    skill = replace(
        _skill(
            tmp_path,
            execution=SkillExecution(
                agent="general",
                tools=(),
                approval="never",
                inputs={"type": "object"},
                outputs={"type": "object"},
                success_criteria=("Reviewed",),
            ),
        ),
        status="candidate",
    )
    kwargs = {
        "skill_registry": _Registry({"strict": skill}),
        "agent_registry": _Registry({"north": SimpleNamespace(domain="general")}),
    }
    assert not validate_flow_capabilities(_flow(tmp_path), **kwargs).valid
    assert validate_flow_capabilities(_flow(tmp_path), allow_candidate_skills=True, **kwargs).valid
    kwargs["agent_registry"] = _Registry({"north": SimpleNamespace(domain="engineering")})
    assert not validate_flow_capabilities(_flow(tmp_path), allow_candidate_skills=True, **kwargs).valid


def test_validation_enforces_inputs_approval_executor_and_tools(tmp_path):
    execution = SkillExecution(
        agent="general",
        tools=("browser",),
        approval="on_mutation",
        inputs={
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
            "additionalProperties": False,
        },
        outputs={"type": "object", "properties": {}},
        success_criteria=("The page was verified.",),
    )
    report = validate_flow_capabilities(
        _flow(tmp_path, inputs={"extra": True}, approval="never"),
        skill_registry=_Registry({"strict": _skill(tmp_path, execution=execution)}),
        agent_registry=_Registry({"north": SimpleNamespace(domain="general")}),
        tool_registry=_Registry({}),
    )

    assert not report.valid
    combined = "; ".join(report.errors)
    assert "minimum 'on_mutation'" in combined
    assert "inputs.url is required" in combined
    assert "inputs.extra is not declared" in combined
    assert "unknown tool 'browser'" in combined


def test_validation_resolves_legacy_dynamic_tool_without_wildcard(tmp_path):
    execution = SkillExecution(
        agent="general",
        tools=("$input.tool",),
        approval="on_mutation",
        inputs={
            "type": "object",
            "properties": {
                "tool": {"type": "string"},
                "arguments": {"type": "object"},
            },
            "required": ["tool", "arguments"],
        },
        outputs={"type": "object", "properties": {}},
        success_criteria=("The named tool completed.",),
    )
    report = validate_flow_capabilities(
        _flow(
            tmp_path,
            inputs={"tool": "browser", "arguments": {}},
            approval="on_mutation",
        ),
        skill_registry=_Registry({"strict": _skill(tmp_path, execution=execution)}),
        agent_registry=_Registry({"north": SimpleNamespace(domain="general")}),
        tool_registry=_Registry({"browser": object()}),
    )

    assert report.valid


# ---- the inputs a run must be given ----


def _reading(tmp_path, *, inputs=None, instructions="Execute the contract."):
    """An active flow of one inline step, which needs no skill registry to check."""
    flow = _flow(tmp_path, inputs=inputs, skill="")
    return replace(flow, steps=(replace(flow.steps[0], instructions=instructions),))


def test_needed_inputs_are_the_run_inputs_the_steps_read(tmp_path):
    flow = _reading(
        tmp_path,
        inputs={
            "window": "${inputs.window}",
            "filters": {"cap": "${inputs.detail_cap}", "labels": ["${inputs.labels.first}"]},
            "earlier": "${steps.fetch.summary}",
            "written": "newer_than:1d",
        },
        instructions="Save to ${inputs.folder} what ${steps.fetch.summary} lists.",
    )

    assert needed_inputs(flow) == ("detail_cap", "folder", "labels", "window")


def test_a_flow_with_its_values_written_in_its_steps_needs_no_inputs(tmp_path):
    flow = _reading(tmp_path, inputs={"window": "newer_than:1d", "detail_cap": 40})

    assert needed_inputs(flow) == ()
    assert schedulable_flow_error(flow) == ""


def test_a_flow_that_reads_inputs_cannot_go_on_a_schedule(tmp_path):
    """daily-email-summary: tested with inputs, scheduled with none, stopped at every firing."""
    flow = _reading(tmp_path, inputs={"window": "${inputs.window}", "detail_cap": "${inputs.detail_cap}"})

    problem = schedulable_flow_error(flow)

    assert "detail_cap, window" in problem
    assert "write these values in its steps" in problem


def test_a_run_by_hand_needs_only_the_inputs_it_was_not_given(tmp_path):
    flow = _reading(tmp_path, inputs={"window": "${inputs.window}", "detail_cap": "${inputs.detail_cap}"})

    assert schedulable_flow_error(flow, given_inputs={"window": "1d", "detail_cap": 40}) == ""
    assert "its inputs: detail_cap." in missing_inputs_error(flow, given_inputs={"window": "1d"})
