"""Managing a flow from the dashboard: schedule it, run it, test it, activate it, delete it.

These routes are thin over the tools the chat uses, so the tests check the
part that is the page's own: what it refuses, what it returns, and that a run
is visible the moment it starts.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
import yaml
from fastapi import HTTPException
from pydantic import ValidationError

from agents.models import AgentResult
from approval.approval_memory import ApprovalMemory
from approval.models import Card, CardType
from flows.models import flow_fingerprint
from flows.registry import FlowRegistry
from flows.store import FlowRunStore
from jobs.cron_store import UserCronStore
from orchestrator.api_context import ApiServices, bind_services
from policies.self_edit import SelfEditPolicy
from skills.registry import SkillRegistry
from tools.universal.flow_runner import FlowRunner, step_approval_title
from utils.tasks import drain
from web import api as web_api

SKILL = """---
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
"""


def _flow_yaml(name: str, status: str) -> str:
    return yaml.safe_dump(
        {
            "name": name,
            "description": f"Review {name}",
            "status": status,
            "domains": ["general"],
            "steps": [{"name": "look", "skill": "review-item", "instructions": "", "approval": "never"}],
        },
        sort_keys=False,
    )


class FakeAgent:
    name = "north"
    domain = "general"
    config = SimpleNamespace(produces=[])

    async def run(self, payload):
        return AgentResult(output="{}", summary="looked", data={}, tools_used=[])


class FakeAgents:
    def __init__(self) -> None:
        self.agent = FakeAgent()

    @property
    def north(self):
        return self.agent

    def get(self, name: str):
        if name != "north":
            raise KeyError(name)
        return self.agent

    def names(self) -> list[str]:
        return ["north"]


class FakeJobs:
    def __init__(self) -> None:
        self.enqueued: list = []

    async def enqueue(self, job) -> None:
        self.enqueued.append(job)

    async def get(self, job_id):
        return next((job for job in self.enqueued if job.job_id == job_id), None)

    async def list_jobs(self, status=None, limit=100):
        return [job for job in self.enqueued if status is None or job.status == status][:limit]

    async def cancel(self, job_id) -> None:
        self.enqueued = [job for job in self.enqueued if job.job_id != job_id]


class Env:
    def __init__(self, tmp_path) -> None:
        skills_dir = tmp_path / "skills" / "review-item"
        skills_dir.mkdir(parents=True)
        (skills_dir / "SKILL.md").write_text(SKILL, encoding="utf-8")
        self.skills = SkillRegistry(tmp_path / "skills")

        self.builtin_dir = tmp_path / "builtin"
        self.learned_dir = tmp_path / "flows"
        self._add(self.learned_dir, "draft", "candidate")
        self._add(self.learned_dir, "live", "active")
        self._add(self.builtin_dir, "shipped", "active")
        self.flows = FlowRegistry(self.builtin_dir, self.learned_dir)
        self.activate_live()

        self.agents = FakeAgents()
        self.store = FlowRunStore(tmp_path / "runs.db")
        self.cron = UserCronStore(tmp_path / "jobs.db")
        self.jobs = FakeJobs()
        self.runner = FlowRunner(self.flows, self.agents, self.skills, self.store)
        self.services = ApiServices(
            flow_registry=self.flows,
            skill_registry=self.skills,
            agent_registry=self.agents,
            flow_store=self.store,
            flow_runner=self.runner,
            cron_store=self.cron,
            job_processor=self.jobs,
            north_home=tmp_path,
        )

    @staticmethod
    def _add(base, name: str, status: str) -> None:
        directory = base / name
        directory.mkdir(parents=True)
        (directory / "FLOW.yaml").write_text(_flow_yaml(name, status), encoding="utf-8")

    def activate_live(self) -> None:
        for name in ("live", "shipped"):
            flow = self.flows.get(name)
            data = yaml.safe_load((flow.directory / "FLOW.yaml").read_text(encoding="utf-8"))
            data["activation_fingerprint"] = flow_fingerprint(flow, self.skills.get)
            (flow.directory / "FLOW.yaml").write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        self.flows.reload()


@pytest.fixture
def env(tmp_path):
    environment = Env(tmp_path)
    with bind_services(environment.services):
        yield environment


async def test_an_active_flow_can_be_put_on_a_daily_schedule(env) -> None:
    created = await web_api.create_flow_schedule(
        "live", web_api.FlowScheduleCreate(label="Morning look", hour=7, minute=30, days="weekdays")
    )

    assert created["flow"] == "live"
    assert created["cadence"] == "weekdays"
    row = await env.cron.get(created["name"])
    assert row["flow"] == "live" and row["hour"] == 7 and row["minute"] == 30


@pytest.mark.parametrize("model", [web_api.FlowScheduleCreate, web_api.FlowScheduleUpdate])
@pytest.mark.parametrize("field", ["tz", "timezone"])
def test_flow_schedule_requests_have_no_timezone_input(model, field) -> None:
    assert field not in model.model_fields
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        model(hour=9, **{field: "Asia/Kolkata"})


async def test_dashboard_flow_schedules_use_the_configured_timezone(env, monkeypatch) -> None:
    import utils.time as time_utils

    monkeypatch.setattr(time_utils, "_configured_timezone_name", "Asia/Kolkata")
    created = await web_api.create_flow_schedule("live", web_api.FlowScheduleCreate(hour=9, minute=30))
    assert created["tz"] == "Asia/Kolkata"
    updated = await web_api.update_flow_schedule(created["name"], web_api.FlowScheduleUpdate(hour=10))
    assert updated["tz"] == "Asia/Kolkata"


async def test_a_candidate_cannot_be_scheduled(env) -> None:
    with pytest.raises(HTTPException) as refused:
        await web_api.create_flow_schedule("draft", web_api.FlowScheduleCreate(hour=7))

    assert refused.value.status_code == 422
    assert "not active" in refused.value.detail


async def test_a_schedule_needs_exactly_one_kind_of_timing(env) -> None:
    with pytest.raises(HTTPException) as refused:
        await web_api.create_flow_schedule("live", web_api.FlowScheduleCreate())

    assert refused.value.status_code == 422


async def test_an_unknown_flow_is_a_404(env) -> None:
    with pytest.raises(HTTPException) as refused:
        await web_api.create_flow_schedule("nope", web_api.FlowScheduleCreate(hour=7))

    assert refused.value.status_code == 404


async def test_a_single_run_at_a_set_time_is_queued_as_a_job_for_the_flow(env) -> None:
    created = await web_api.create_flow_schedule("live", web_api.FlowScheduleCreate(run_at="2099-01-01T09:00"))

    assert created["type"] == "one-shot"
    assert env.jobs.enqueued[0].payload["flow"] == "live"


async def test_a_flows_schedule_can_be_paused_retimed_and_deleted(env) -> None:
    created = await web_api.create_flow_schedule("live", web_api.FlowScheduleCreate(hour=7))
    name = created["name"]

    paused = await web_api.update_flow_schedule(name, web_api.FlowScheduleUpdate(enabled=False))
    assert paused["enabled"] is False

    retimed = await web_api.update_flow_schedule(name, web_api.FlowScheduleUpdate(hour=9, minute=15))
    assert (retimed["hour"], retimed["minute"]) == (9, 15)

    assert await web_api.delete_flow_schedule(name) is None
    assert await env.cron.get(name) is None


async def test_a_schedule_north_ships_can_be_paused_retimed_and_restored(env) -> None:
    """A built-in has no stored row until its first edit; the page's Pause and Edit were a 404."""
    paused = await web_api.update_flow_schedule("task_context_cleanup", web_api.FlowScheduleUpdate(enabled=False))
    assert paused["enabled"] is False and paused["flow"] == "nightly-cleanup"

    retimed = await web_api.update_flow_schedule("task_context_cleanup", web_api.FlowScheduleUpdate(hour=4))
    assert retimed["hour"] == 4 and retimed["enabled"] is False

    assert await web_api.delete_flow_schedule("task_context_cleanup") is None
    assert await env.cron.get("task_context_cleanup") is None  # back to the shipped schedule


async def test_a_schedule_north_ships_cannot_be_deleted_only_paused(env) -> None:
    with pytest.raises(HTTPException) as refused:
        await web_api.delete_flow_schedule("task_context_cleanup")

    assert refused.value.status_code == 409
    assert "Pause it" in refused.value.detail


async def test_only_schedules_that_run_a_flow_are_managed_here(env) -> None:
    await env.cron.add(name="stretch", agent="general", task="stretch", hour=9, minute=0, weekdays=None)

    with pytest.raises(HTTPException) as missing:
        await web_api.update_flow_schedule("stretch", web_api.FlowScheduleUpdate(enabled=False))
    with pytest.raises(HTTPException) as also_missing:
        await web_api.delete_flow_schedule("stretch")

    assert missing.value.status_code == 404
    assert also_missing.value.status_code == 404
    assert await env.cron.get("stretch") is not None


async def test_a_test_run_is_visible_at_once_and_finishes_in_the_background(env) -> None:
    started = await web_api.start_flow_run("draft", web_api.FlowRunRequest(mode="test"))

    assert started["trigger"] == "test"
    assert env.store.get(started["run_id"]) is not None
    await drain()

    run = env.store.get(started["run_id"])
    assert run.status == "completed"
    assert run.test_mode and run.trigger == "test"
    assert run.task_id == started["task_id"]


async def test_dashboard_passes_inputs_and_can_test_candidate_skills_without_activation(env) -> None:
    path = env.skills.get("review-item").directory / "SKILL.md"
    path.write_text(path.read_text().replace("domains: [general]", "domains: [general]\nstatus: candidate"))
    env.skills.reload()
    started = await web_api.start_flow_run("draft", web_api.FlowRunRequest(mode="test", inputs={"value": "saved"}))
    await drain()
    run = env.store.get(started["run_id"])
    assert run.status == "completed" and run.inputs == {"value": "saved"}
    assert env.skills.get("review-item").status == "candidate"


async def test_a_real_run_of_a_candidate_is_refused(env) -> None:
    with pytest.raises(HTTPException) as refused:
        await web_api.start_flow_run("draft", web_api.FlowRunRequest(mode="execute"))

    assert refused.value.status_code == 422
    assert "not active" in refused.value.detail
    assert env.store.list_runs() == []


async def test_an_active_flow_can_be_run_by_hand(env) -> None:
    started = await web_api.start_flow_run("live", web_api.FlowRunRequest(mode="execute"))
    await drain()

    run = env.store.get(started["run_id"])
    assert run.status == "completed" and run.trigger == "manual" and not run.test_mode


async def test_a_run_that_blows_up_pauses_where_it_was_not_left_running(env, monkeypatch) -> None:
    """#33: an error pauses the run, resumable, rather than failing it or leaving it running."""

    async def explode(*args, **kwargs):
        raise RuntimeError("provider fell over")

    monkeypatch.setattr(env.runner, "run", explode)

    started = await web_api.start_flow_run("draft", web_api.FlowRunRequest(mode="test"))
    await drain()

    run = env.store.get(started["run_id"])
    assert run.status == "paused"
    assert "provider fell over" in run.error


async def test_a_candidate_is_offered_activation_only_after_a_passing_test(env) -> None:
    assert (await web_api.get_flow("draft"))["tested_run_id"] == ""

    started = await web_api.start_flow_run("draft", web_api.FlowRunRequest(mode="test"))
    await drain()

    assert (await web_api.get_flow("draft"))["tested_run_id"] == started["run_id"]


async def test_a_tested_candidate_can_be_activated_and_then_scheduled(env) -> None:
    started = await web_api.start_flow_run("draft", web_api.FlowRunRequest(mode="test"))
    await drain()

    activated = await web_api.activate_flow("draft", web_api.FlowActivation(test_run_id=started["run_id"]))

    assert activated["status"] == "active"
    scheduled = await web_api.create_flow_schedule("draft", web_api.FlowScheduleCreate(hour=8))
    assert scheduled["flow"] == "draft"


# ---- a scheduled run gets no inputs ----
#
# daily-email-summary read ${inputs.window} and ${inputs.detail_cap}. Its test run was
# given both, so it went live, and it was put on a schedule. A schedule gives no
# inputs: the run stopped at 9:00 every day with "Missing input reference".

_READS = {"window": "${inputs.window}", "detail_cap": "${inputs.detail_cap}"}
_GIVEN = {"window": "newer_than:1d", "detail_cap": 40}


def _make_it_read_inputs(env, name: str) -> None:
    """Rewrite the flow *name* so that its step reads two run inputs. Its status stays as it is."""
    path = env.flows.get(name).directory / "FLOW.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["steps"][0]["inputs"] = dict(_READS)
    data.pop("activation_fingerprint", None)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    env.flows.reload()


async def test_a_flow_that_reads_inputs_goes_live_and_is_refused_a_schedule(env) -> None:
    _make_it_read_inputs(env, "draft")
    started = await web_api.start_flow_run("draft", web_api.FlowRunRequest(mode="test", inputs=_GIVEN))
    await drain()
    await web_api.activate_flow("draft", web_api.FlowActivation(test_run_id=started["run_id"]))

    with pytest.raises(HTTPException) as refused:
        await web_api.create_flow_schedule("draft", web_api.FlowScheduleCreate(hour=9))

    assert refused.value.status_code == 422
    assert "detail_cap, window" in refused.value.detail
    assert "write these values in its steps" in refused.value.detail
    assert await env.cron.list() == []


async def test_a_flow_that_reads_inputs_runs_by_hand_only_when_it_is_given_them(env) -> None:
    _make_it_read_inputs(env, "draft")
    started = await web_api.start_flow_run("draft", web_api.FlowRunRequest(mode="test", inputs=_GIVEN))
    await drain()
    await web_api.activate_flow("draft", web_api.FlowActivation(test_run_id=started["run_id"]))

    with pytest.raises(HTTPException) as refused:
        await web_api.start_flow_run("draft", web_api.FlowRunRequest(mode="execute", inputs={"window": "1d"}))
    assert refused.value.status_code == 422 and "detail_cap" in refused.value.detail

    run = await web_api.start_flow_run("draft", web_api.FlowRunRequest(mode="execute", inputs=_GIVEN))
    await drain()
    assert env.store.get(run["run_id"]).status == "completed"


async def test_a_scheduled_flow_edited_to_read_inputs_is_not_switched_on(env) -> None:
    await web_api.create_flow_schedule("live", web_api.FlowScheduleCreate(hour=9))
    _make_it_read_inputs(env, "live")
    path = env.flows.get("live").directory / "FLOW.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("status: active", "status: candidate"), encoding="utf-8")
    env.flows.reload()
    started = await web_api.start_flow_run("live", web_api.FlowRunRequest(mode="test", inputs=_GIVEN))
    await drain()

    with pytest.raises(HTTPException) as refused:
        await web_api.activate_flow("live", web_api.FlowActivation(test_run_id=started["run_id"]))

    assert refused.value.status_code == 422
    assert "is on a schedule" in refused.value.detail and "detail_cap, window" in refused.value.detail
    assert env.flows.get("live").status == "candidate"


async def test_activation_without_a_matching_test_is_refused(env) -> None:
    with pytest.raises(HTTPException) as refused:
        await web_api.activate_flow("draft", web_api.FlowActivation(test_run_id="not-a-run"))

    assert refused.value.status_code == 422
    assert env.flows.get("draft").status == "candidate"


async def test_a_built_in_flow_needs_no_activation(env) -> None:
    with pytest.raises(HTTPException) as refused:
        await web_api.activate_flow("shipped", web_api.FlowActivation(test_run_id="x"))

    assert refused.value.status_code == 409


async def test_a_flow_whose_skill_changed_after_activation_cannot_be_scheduled_or_run(env) -> None:
    skill_file = env.skills.get("review-item")
    path = skill_file.directory / "SKILL.md"
    path.write_text(path.read_text(encoding="utf-8") + "\nAlso check the footer.\n", encoding="utf-8")
    env.skills.reload()

    with pytest.raises(HTTPException) as scheduling:
        await web_api.create_flow_schedule("live", web_api.FlowScheduleCreate(hour=7))
    with pytest.raises(HTTPException) as running:
        await web_api.start_flow_run("live", web_api.FlowRunRequest(mode="execute"))

    assert "changed after activation" in scheduling.value.detail
    assert running.value.status_code == 422


async def test_an_active_flow_whose_skill_changed_is_offered_activation_again_after_a_test(env) -> None:
    """It still said "active", so the page offered no Activate button, while its schedule refused to run it."""
    path = env.skills.get("review-item").directory / "SKILL.md"
    path.write_text(path.read_text(encoding="utf-8") + "\nAlso check the footer.\n", encoding="utf-8")
    env.skills.reload()

    before = await web_api.get_flow("live")
    started = await web_api.start_flow_run("live", web_api.FlowRunRequest(mode="test"))
    await drain()
    tested = await web_api.get_flow("live")
    activated = await web_api.activate_flow("live", web_api.FlowActivation(test_run_id=started["run_id"]))

    assert before["changed_since_activation"] is True and before["tested_run_id"] == ""
    assert tested["tested_run_id"] == started["run_id"]
    assert activated["changed_since_activation"] is False
    scheduled = await web_api.create_flow_schedule("live", web_api.FlowScheduleCreate(hour=7))
    assert scheduled["flow"] == "live"


async def test_an_unchanged_active_flow_is_not_offered_activation(env) -> None:
    started = await web_api.start_flow_run("live", web_api.FlowRunRequest(mode="test"))
    await drain()

    detail = await web_api.get_flow("live")
    assert started["run_id"] and detail["tested_run_id"] == "" and detail["changed_since_activation"] is False


def test_the_management_routes_are_mounted_where_the_page_calls_them() -> None:
    routes = {(route.path, method) for route in web_api.router.routes for method in getattr(route, "methods", ())}

    assert ("/web/api/flow-definitions/{name}/schedules", "POST") in routes
    assert ("/web/api/flow-schedules/{schedule}", "PATCH") in routes
    assert ("/web/api/flow-schedules/{schedule}", "DELETE") in routes
    assert ("/web/api/flow-definitions/{name}/runs", "POST") in routes
    assert ("/web/api/flow-definitions/{name}/activate", "POST") in routes
    assert ("/web/api/flow-runs", "GET") in routes


async def test_activation_from_the_page_does_not_go_through_the_self_edit_guarded_tool(env) -> None:
    """The registered create_flow refuses files north did not write itself, and a
    flow made from the page is exactly that. Activating one must still work."""

    class GuardedRegistry:
        def get(self, name: str):
            raise AssertionError(f"the page must not use the registered {name!r} tool")

    started = await web_api.start_flow_run("draft", web_api.FlowRunRequest(mode="test"))
    await drain()

    services = env.services.replace(tool_registry=GuardedRegistry())
    with bind_services(services):
        activated = await web_api.activate_flow("draft", web_api.FlowActivation(test_run_id=started["run_id"]))

    assert activated["status"] == "active"


async def test_deleting_a_flow_takes_its_schedules_and_queued_runs_with_it(env) -> None:
    scheduled = await web_api.create_flow_schedule("live", web_api.FlowScheduleCreate(hour=7))
    await web_api.create_flow_schedule("live", web_api.FlowScheduleCreate(run_at="2099-01-01T09:00"))
    await env.cron.add(name="stretch", agent="general", task="stretch", hour=9, minute=0, weekdays=None)

    assert await web_api.delete_flow("live") is None

    assert await env.cron.get(scheduled["name"]) is None
    assert env.jobs.enqueued == []
    # Schedules of other things are left alone.
    assert await env.cron.get("stretch") is not None


async def test_deleting_a_flow_with_no_schedules_still_works(env) -> None:
    assert await web_api.delete_flow("draft") is None


class FakeInteraction:
    def __init__(self) -> None:
        self.withdrawn: list[str] = []

    def withdraw(self, *, task_id: str, source: str) -> None:
        self.withdrawn.append(task_id)


async def test_deleting_a_flow_removes_its_runs_and_closes_the_cards_their_stops_left(env) -> None:
    interaction = FakeInteraction()
    runner = FlowRunner(env.flows, env.agents, env.skills, env.store, interaction)
    env.store.create(run_id="stopped", flow_name="live", task_id="job1")
    env.store.update("stopped", status="paused", current_step=0, outputs=[], error="the tool broke")
    env.store.create(run_id="done", flow_name="live", task_id="job2")
    env.store.update("done", status="completed", current_step=1, outputs=[])
    env.store.create(run_id="other", flow_name="draft", task_id="job3")

    with bind_services(replace(env.services, flow_runner=runner)):
        await web_api.delete_flow("live")

    assert interaction.withdrawn == ["job1"]
    # A new flow named "live" would otherwise show them as its own history.
    assert [run.run_id for run in env.store.list_runs()] == ["other"]


async def test_a_flow_with_a_run_still_going_is_not_deleted(env) -> None:
    env.store.create(run_id="going", flow_name="live", task_id="job1")  # perhaps waiting on its step's card

    with pytest.raises(HTTPException) as refused:
        await web_api.delete_flow("live")

    assert refused.value.status_code == 409
    assert env.flows.get("live").name == "live"
    assert env.store.get("going").status == "running"


async def test_deleting_a_flow_forgets_the_approvals_of_its_step_cards(env, tmp_path) -> None:
    """Autonomous mode would otherwise approve the same step, unasked, in a flow made again."""
    memory = ApprovalMemory(tmp_path / "approval_memory.db")
    for flow in ("live", "draft"):
        card = Card(
            id=flow, type=CardType.APPROVAL, task_id="", agent="general", title=step_approval_title(flow), message=""
        )
        memory.record("general", f"step 'look' of {flow}", "approved", card=card)

    with bind_services(replace(env.services, approval_memory=memory)):
        await web_api.delete_flow("live")

    assert memory.recall("general", "step 'look' of live") is None
    assert memory.recall("general", "step 'look' of draft") == "approved"


async def test_a_deleted_flow_is_no_longer_norths_to_rewrite(env, tmp_path) -> None:
    policy = SelfEditPolicy(env.learned_dir, tmp_path / "mutations", user_document="FLOW.yaml")
    path = env.learned_dir / "authored" / "FLOW.yaml"
    path.parent.mkdir()
    creation = policy.begin(path, "create")
    path.write_text(_flow_yaml("authored", "candidate"), encoding="utf-8")
    policy.commit(creation)
    env.flows.reload()

    await web_api.delete_flow("authored")
    path.parent.mkdir()
    path.write_text(_flow_yaml("authored", "candidate"), encoding="utf-8")  # yours this time

    with pytest.raises(PermissionError, match="was not created by North"):
        policy.begin(path, "update")
