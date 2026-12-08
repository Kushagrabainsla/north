"""A finished flow step is judged against its skill's success criteria; one not done needs attention.

The daily LinkedIn outreach sent nothing on 5 days in a row and every run read "completed" (2026-12-04 to
12-08), so nobody saw it break.
"""

from __future__ import annotations

import json

from flows.store import FlowRunStore
from inference.models import CompletionResponse
from tests.conftest import MockInferenceRouter
from tests.unit.flows.test_runner import FakeAgent, FakeAgents, _skills, _users_flow
from tools.universal.flow_judge import COMPONENT, judge_step
from tools.universal.flow_runner import FlowRunner

_FLOW = """name: demo
description: One review
steps:
  - name: first
    skill: review-item
    instructions: Review the item.
    approval: never
    inputs:
      value: hello
"""


class _Judge(MockInferenceRouter):
    def __init__(self, reply) -> None:
        self.reply = reply
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        if isinstance(self.reply, Exception):
            raise self.reply
        return CompletionResponse(text=json.dumps(self.reply), model_used="m", tokens_in=1, tokens_out=1, cost_usd=0)


async def test_the_judge_reads_the_criteria_and_the_output_and_answers() -> None:
    judge = _Judge({"met": "no", "reason": "sent is 0"})

    judged = await judge_step(judge, ("At least one request was sent",), {"sent": 0}, ["browser"])

    assert (judged.met, judged.reason, judged.needs_attention) == ("no", "sent is 0", True)
    prompt = judge.requests[0].prompt
    assert "At least one request was sent" in prompt and '"sent": 0' in prompt
    assert judge.requests[0].component == COMPONENT


async def test_a_judge_that_cannot_answer_says_unknown() -> None:
    assert (await judge_step(_Judge(RuntimeError("down")), ("x",), {}, [])).met == "unknown"
    assert (await judge_step(_Judge({"met": "maybe"}), ("x",), {}, [])).met == "unknown"


async def test_a_step_its_judge_finds_not_done_leaves_the_run_needing_attention(tmp_path) -> None:
    runner = FlowRunner(
        _users_flow(tmp_path, _FLOW),
        FakeAgents(FakeAgent()),
        _skills(tmp_path),
        FlowRunStore(tmp_path / "runs.db"),
        judge_router=_Judge({"met": "no", "reason": "the review result is empty"}),
    )

    run = await runner.run("demo", inputs={})

    assert run.status == "completed"
    assert run.outputs[0]["data"]["judged"] == {"met": "no", "reason": "the review result is empty"}
    assert run.error == "Step 'first' did not do its job: the review result is empty"


async def test_a_step_its_judge_finds_done_ends_as_before(tmp_path) -> None:
    runner = FlowRunner(
        _users_flow(tmp_path, _FLOW),
        FakeAgents(FakeAgent()),
        _skills(tmp_path),
        FlowRunStore(tmp_path / "runs.db"),
        judge_router=_Judge({"met": "yes", "reason": "a result was returned"}),
    )

    run = await runner.run("demo", inputs={})

    assert run.status == "completed" and run.error == ""


class _Told:
    def __init__(self) -> None:
        self.delivered = []

    async def deliver(self, **kwargs):
        self.delivered.append(kwargs)


async def test_you_are_told_a_run_needs_attention_not_that_it_is_ready(tmp_path) -> None:
    told = _Told()
    runner = FlowRunner(
        _users_flow(tmp_path, _FLOW),
        FakeAgents(FakeAgent()),
        _skills(tmp_path),
        FlowRunStore(tmp_path / "runs.db"),
        told,
        judge_router=_Judge({"met": "no", "reason": "sent is 0"}),
    )
    run = await runner.run("demo", inputs={})

    await runner._deliver(run)

    assert told.delivered[0]["title"] == "demo needs attention"
    assert told.delivered[0]["message"].startswith("Step 'first' did not do its job: sent is 0")
