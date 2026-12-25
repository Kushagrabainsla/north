"""One way to run work: what a run does besides calling the model, pinned for both kinds of run.

Issue #181, problem 5. A chat task ran through the orchestrator, and a flow run
through its own runner, so everything around the model existed twice or only
for the chat task. Now there is one lifecycle (`Orchestrator._process`), and a
kind of run supplies only its work: a chat request is one free agent step, and a
flow run is its ordered steps (`FlowRunner._steps`).

Each test below is one row of the issue's table: a thing that happens around the
model. Where the rule is the same for both kinds the test runs for both. Where a
kind keeps a policy of its own the test says so. The model and the tools are
faked; the orchestrator, the flow runner, the run record, the ledger, the
approval store and the stream are the real ones, wired as `orchestrator/app.py` wires them.

The last test replays one scripted chat task and one scripted flow run and
compares their run-record rows.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agents.inbox import TaskInbox
from agents.models import AgentResult
from approval.interaction import UserInteraction
from approval.models import ApprovalDecision, Card, CardType
from approval.notices import NoticeStore
from approval.store import ApprovalStore
from config.dependencies import _run_record
from flows import FlowRunStore
from flows.registry import FlowRegistry
from inference.exceptions import AllModelsRateLimitedError
from jobs.models import Job, JobType
from jobs.sqlite_processor import SQLiteJobProcessor
from ledger import CHAT, FLOW, LedgerFilters, LedgerSource, RunStore, SQLiteLedgerWriter, status_of
from orchestrator.constants import MAX_CONCURRENT_TASKS, MAX_RESUME_ATTEMPTS
from orchestrator.exceptions import TaskCapacityError
from orchestrator.failure_handler import FailureHandler
from orchestrator.models import TaskRequest
from orchestrator.orchestrator import Orchestrator
from orchestrator.reconcile import pause_cut_off_runs, recover_interrupted_tasks
from orchestrator.running_tasks import RunningTaskStore
from orchestrator.stream import EventStreamManager
from orchestrator.watchdog import _sweep as watchdog_sweep
from tests.conftest import wait_until
from tests.unit.flows.test_runner import FakeAgents, SavingAgent, _checked_skill, _skills
from tests.unit.ledger.test_runs import _older_install
from tools.universal.flow_runner import STOPPED_RUN_SOURCE, FlowRunner
from tools.universal.run_flow import RunFlowTool
from utils.tasks import drain

KINDS = pytest.mark.parametrize("kind", [CHAT, FLOW])

_FLOW = """name: demo
description: Two steps
steps:
  - name: first
    skill: review-item
    instructions: Inspect one item.
    approval: never
  - name: second
    skill: review-item
    instructions: Report on it.
    approval: never
"""
_UPKEEP = """name: upkeep
description: north's own housekeeping
steps:
  - name: tidy
    skill: review-item
    instructions: Tidy up.
    approval: never
"""
_BRIEFING = """name: briefing
description: The flow an older install had runs of
steps:
  - name: collect
    skill: review-item
    instructions: Collect the news.
    approval: never
  - name: write
    skill: review-item
    instructions: Write the briefing.
    approval: never
"""
_CAREFUL = """name: careful
description: A step that asks first
steps:
  - name: act
    skill: review-item
    instructions: Do it.
    approval: before_step
"""
_NO_MODEL = AllModelsRateLimitedError("No models available")


def _card(task_id: str) -> Card:
    """A card the run left for you: an approval it waits on."""
    return Card(id="c1", type=CardType.APPROVAL, task_id=task_id, agent="north", title="Send it?", message="?")


class Model:
    """The scripted model: north, with no tools of its own. Each call takes the next line of the script.

    A line is "answer", "act" (begin to change something, then answer), an exception to
    raise, or an `asyncio.Event` to wait for. With the script used up, it answers.
    """

    name = "north"
    domain = "general"
    config = SimpleNamespace()
    deps = SimpleNamespace(agent_run_store=None)

    def __init__(self, tasks: RunningTaskStore, inbox: TaskInbox) -> None:
        self.script: list[Any] = []
        self.payloads: list[Any] = []
        # What the run record said when the model was first called: the record is written before work starts.
        self.record_at_first_call: list[str] = []
        self.read: list[str] = []
        self._tasks = tasks
        self._inbox = inbox

    async def run(self, payload):
        self.payloads.append(payload)
        if len(self.payloads) == 1:
            self.record_at_first_call = [run.status for run in self._tasks.runs.list_for_task(payload.task_id)]
        await self._tasks.heartbeat(payload.task_id)  # as the agent loop does at each step
        self.read += self._inbox.read(payload.task_id, 0)
        line = self.script.pop(0) if self.script else "answer"
        if isinstance(line, asyncio.Event):
            await line.wait()
        elif isinstance(line, Exception):
            raise line
        elif line == "act":
            await self._tasks.mark_side_effect(payload.task_id)  # as the agent does before a change
        return AgentResult(
            output="done", summary="done", data={"value": "done"}, tools_used=["echo"], run_id=payload.run_id
        )


class Tools:
    """The tool registry's part in a run's end: each tool closes what it opened for the task (a browser tab)."""

    def __init__(self) -> None:
        self.ended: list[str] = []

    async def end_task(self, task_id: str) -> None:
        self.ended.append(task_id)

    def names_written_by_north(self) -> list[str]:
        return []


class Costs:
    """What the task's model calls cost so far, as the cost tracker keeps it."""

    def __init__(self) -> None:
        self.spent: dict[str, float] = {}

    def pop_task_cost(self, task_id: str) -> float:
        return self.spent.pop(task_id, 0.0)


class Learning:
    def __init__(self) -> None:
        self.runs = 0

    async def run_once(self) -> None:
        self.runs += 1


class GoalCheck:
    def __init__(self) -> None:
        self.checked: list[str] = []

    async def check_alignment(self, prompt: str, task_id: str = ""):
        self.checked.append(task_id)
        return True, "", "fits"


@dataclass
class North:
    """north's run machinery with a scripted model, wired as `orchestrator/app.py` wires it."""

    home: Path
    orchestrator: Orchestrator
    runner: FlowRunner
    runs: RunStore
    tasks: RunningTaskStore
    flows: FlowRunStore
    ledger: SQLiteLedgerWriter
    approvals: ApprovalStore
    notices: NoticeStore
    model: Model
    tools: Tools
    costs: Costs
    learning: Learning
    goal_check: GoalCheck
    events: list[tuple[str, str]]
    ended: list[str]
    background: list[asyncio.Task] = field(default_factory=list)
    firings: dict[str, asyncio.Task] = field(default_factory=dict)

    async def start(self, kind: str, *, upkeep: bool = False) -> str:
        """Start one run of *kind* and return its task id: a chat request, or a schedule's firing of a flow."""
        if kind == CHAT:
            return (await self.orchestrator.submit_task(TaskRequest(prompt="please look at this"))).task_id
        task_id = f"job-{len(self.background) + 1}"
        flow = "upkeep" if upkeep else "demo"
        self.firings[task_id] = asyncio.create_task(RunFlowTool(self.runner).run_scheduled(flow, task_id))
        self.background.append(self.firings[task_id])
        return task_id

    async def until(self, task_id: str, *statuses: str) -> None:
        """Wait until the run has stopped or ended as one of *statuses*, and nothing works on it any more."""
        await wait_until(lambda: self.status(task_id) in statuses, what=f"{task_id} to be {statuses}")
        await wait_until(lambda: task_id not in self.orchestrator.active_task_ids, what=f"{task_id} to wind down")
        if (firing := self.firings.get(task_id)) is not None:
            await wait_until(firing.done, what=f"the firing of {task_id} to return")
        await self.settled()

    async def until_called(self, times: int = 1) -> None:
        await wait_until(lambda: len(self.model.payloads) >= times, what="the model to be called")

    async def settled(self) -> None:
        """Let what the run started in the background land: ledger rows, cleanup, learning."""
        for _ in range(5):
            await asyncio.sleep(0)
            await drain()
        await asyncio.gather(*[job for job in self.background if job.done()], return_exceptions=True)

    def status(self, task_id: str) -> str:
        run = self.runs.task_run(task_id, live_only=False)
        return run.status if run is not None else ""

    def record(self, task_id: str):
        return self.runs.task_run(task_id, live_only=False)

    async def rows(self, task_id: str):
        return await self.ledger.query(LedgerFilters(task_id=task_id, limit=500, order_asc=True))

    async def lifecycle(self, task_id: str) -> list[str]:
        """The task's lifecycle rows, oldest first."""
        return [row.action for row in await self.rows(task_id) if (row.action or "").startswith("task_")]

    async def wake(self) -> None:
        """The model is back, or there is room: the one queue that every waiting run is in starts them again."""
        calls = len(self.model.payloads)
        self.orchestrator.notify_model_recovery()
        loop = asyncio.create_task(self.orchestrator.drain_queued_tasks_loop(poll_interval=0.01))
        try:
            await wait_until(lambda: len(self.model.payloads) > calls, what="the queue to start a waiting run")
        finally:
            loop.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await loop

    async def restart(self, **options) -> None:
        """north stopped while its runs worked, and starts again: the work is gone, the record is not."""
        for task in [*self.orchestrator._active_tasks.values(), *self.background]:
            task.cancel()
        await asyncio.gather(*self.orchestrator._active_tasks.values(), *self.background, return_exceptions=True)
        self.background.clear()
        self.firings.clear()
        self.orchestrator._active_tasks.clear()
        deps = SimpleNamespace(running_task_store=self.tasks, ledger=self.ledger)
        await recover_interrupted_tasks(deps, self.orchestrator, max_age_seconds=3600, **options)
        await self.runner.ask_about_unasked_stops()

    async def close(self) -> None:
        for task in [*self.orchestrator._active_tasks.values(), *self.background]:
            task.cancel()
        await asyncio.gather(*self.orchestrator._active_tasks.values(), *self.background, return_exceptions=True)
        await drain()


def _wire(tmp_path: Path, runs: RunStore) -> North:
    """Wire north's run machinery over *runs*, with the flows of this file in its registry."""
    flows_here = (
        ("demo", _FLOW, "learned"),
        ("briefing", _BRIEFING, "learned"),
        ("careful", _CAREFUL, "learned"),
        ("upkeep", _UPKEEP, "builtin"),
    )
    for name, text, folder in flows_here:
        directory = tmp_path / folder / name
        directory.mkdir(parents=True)
        (directory / "FLOW.yaml").write_text(text, encoding="utf-8")
    tasks, flows = RunningTaskStore(runs), FlowRunStore(runs)
    ledger = SQLiteLedgerWriter(tmp_path / "ledger.db")
    stream = EventStreamManager()
    events: list[tuple[str, str]] = []
    emit = stream.emit

    async def recorded(task_id: str, event: str, data: dict[str, Any]) -> None:
        events.append((task_id, event))
        await emit(task_id, event, data)

    stream.emit = recorded
    approvals, notices, inbox = ApprovalStore(), NoticeStore(), TaskInbox()
    interaction = UserInteraction(approvals, stream_manager=stream, ledger=ledger, notices=notices)
    model = Model(tasks, inbox)
    tools, costs, learning, goal_check = Tools(), Costs(), Learning(), GoalCheck()
    orchestrator = Orchestrator(
        ledger=ledger,
        agent=model,
        north_star_checker=goal_check,
        failure_handler=FailureHandler(stream_manager=stream, base_cooldown_seconds=0),
        interaction=interaction,
        stream_manager=stream,
        approval_store=approvals,
        tracked_router=costs,
        tool_registry=tools,
        extraction_pipeline=learning,
        running_task_store=tasks,
        stuck_task_max_age_seconds=3600,
        idempotency_window_seconds=0,
        task_inbox=inbox,
    )
    ended: list[str] = []
    orchestrator.when_task_ends(ended.append)
    runner = FlowRunner(
        FlowRegistry(tmp_path / "builtin", tmp_path / "learned"),
        FakeAgents(model),
        _skills(tmp_path),
        flows,
        interaction,
    )
    runner.use_lifecycle(orchestrator)
    return North(
        home=tmp_path,
        orchestrator=orchestrator,
        runner=runner,
        runs=runs,
        tasks=tasks,
        flows=flows,
        ledger=ledger,
        approvals=approvals,
        notices=notices,
        model=model,
        tools=tools,
        costs=costs,
        learning=learning,
        goal_check=goal_check,
        events=events,
        ended=ended,
    )


@pytest.fixture
async def north(tmp_path: Path):
    system = _wire(tmp_path, RunStore(tmp_path / "runs.db"))
    yield system
    await system.close()


@pytest.fixture
async def upgraded(tmp_path: Path):
    """north started on the home of an older install: its two run files are read into the one record."""
    _older_install(tmp_path)
    with sqlite3.connect(tmp_path / "flow_runs.db") as conn:
        conn.execute("UPDATE flow_runs SET flow_fingerprint = ''")  # begun before the flow's version was recorded
    system = _wire(tmp_path, _run_record(tmp_path))  # as north opens the record when it starts
    yield system
    await system.close()


# ── Durable state: one record, written before work starts ─────────────────────


@KINDS
async def test_the_run_record_is_written_before_the_model_is_called_and_kept_when_the_run_ends(north, kind) -> None:
    task_id = await north.start(kind)
    await north.until(task_id, "completed")

    assert north.model.record_at_first_call == ["running"]
    record = north.record(task_id)
    assert (record.kind, record.status, record.owns_task) == (kind, "completed", True)
    assert record.ended_at and record.created_at <= record.ended_at
    assert await north.tasks.get(task_id) is None  # ended: no longer in flight


# ── Lifecycle rows, status values, the Tasks page and get_task: one source ────


@KINDS
async def test_the_ledger_has_the_same_lifecycle_rows_and_every_reader_agrees(north, kind) -> None:
    task_id = await north.start(kind)
    await north.until(task_id, "completed")

    rows = await north.rows(task_id)
    assert await north.lifecycle(task_id) == ["task_received", "task_completed"]
    ending = next(row for row in rows if row.action == "task_completed")
    assert ending.source == LedgerSource.SYSTEM
    # The readers: the record, the ledger rows (the Tasks page works from them), and get_task.
    assert status_of(list(reversed(rows))).value == north.status(task_id) == "completed"
    assert (await north.orchestrator.get_task(task_id)).status == "completed"


async def test_a_flow_run_is_named_for_its_flow_and_its_name_is_not_read_as_your_request(north) -> None:
    task_id = await north.start(FLOW)
    await north.until(task_id, "completed")

    start = (await north.rows(task_id))[0]
    assert (start.action, start.input, start.source) == ("task_received", "demo: scheduled flow run", LedgerSource.FLOW)
    assert start.agent_output["flow"] == "demo" and start.agent_output["trigger"] == "schedule"


# ── Waiting for a model: one wait, never a failure ────────────────────────────


@KINDS
async def test_a_missing_model_queues_the_run_and_the_one_queue_starts_it_again(north, kind) -> None:
    north.model.script = [_NO_MODEL]
    task_id = await north.start(kind)
    await north.until(task_id, "queued")

    assert (await north.orchestrator.get_task(task_id)).status == "queued"
    assert "Waiting for a model" in north.record(task_id).reason
    assert north.approvals.pending() == []  # it waits by itself: nothing asks you
    assert await north.lifecycle(task_id) == ["task_received", "task_queued"]  # never failed, never paused

    await north.wake()
    await north.until(task_id, "completed")

    assert await north.lifecycle(task_id) == ["task_received", "task_queued", "task_retrying", "task_completed"]
    # It ran again under the same task id, so the approval layer's record of what it sent still holds.
    assert {payload.task_id for payload in north.model.payloads} == {task_id}


@KINDS
async def test_a_run_that_waits_again_and_again_never_fails_for_it(north, kind) -> None:
    north.model.script = [_NO_MODEL, _NO_MODEL, _NO_MODEL, _NO_MODEL]
    task_id = await north.start(kind)
    for _ in range(3):
        await north.until(task_id, "queued")
        await north.wake()
    await north.until(task_id, "queued")

    assert north.record(task_id).attempt == 4  # counted for the backoff, never used up
    north.model.script = []
    await north.wake()
    await north.until(task_id, "completed")


async def test_a_flow_run_that_waited_goes_on_at_the_step_it_stopped_on(north) -> None:
    north.model.script = ["answer", _NO_MODEL]
    task_id = await north.start(FLOW)
    await north.until(task_id, "queued")
    assert north.record(task_id).step == 1  # the first step is done and is not run again

    await north.wake()
    await north.until(task_id, "completed")

    steps = [payload.prompt.splitlines()[0] for payload in north.model.payloads]
    assert [step.count("'first'") for step in steps] == [1, 0, 0]


# ── Pause, resume and cancel by you ───────────────────────────────────────────


@KINDS
async def test_you_can_pause_a_run_and_resume_it(north, kind) -> None:
    gate = asyncio.Event()
    north.model.script = [gate]
    task_id = await north.start(kind)
    await north.until_called()

    assert await north.orchestrator.pause_task(task_id)
    await north.until(task_id, "paused")
    assert (await north.orchestrator.get_task(task_id)).status == "paused"
    assert north.tools.ended == []  # a paused run keeps what it opened: it goes on

    assert await north.orchestrator.resume_paused_task(task_id)
    await north.until(task_id, "completed")
    assert await north.lifecycle(task_id) == ["task_received", "task_paused", "task_resumed", "task_completed"]


@KINDS
async def test_cancelling_a_run_ends_it_and_releases_what_it_held(north, kind) -> None:
    gate = asyncio.Event()
    north.model.script = [gate]
    task_id = await north.start(kind)
    await north.until_called()
    north.approvals.add(_card(task_id))
    north.costs.spent[task_id] = 0.5

    assert await north.orchestrator.cancel_task(task_id)
    await north.settled()

    assert north.status(task_id) == "cancelled"
    assert (await north.lifecycle(task_id))[-1] == "task_cancelled"
    assert north.approvals.pending() == []  # its card is released: an answer would do nothing
    assert set(north.tools.ended) == {task_id}  # each tool closed what it opened: the browser tab
    assert north.costs.spent == {}
    assert not await north.orchestrator.cancel_task(task_id)  # an ended run's history is not rewritten


async def test_a_stopped_flow_run_you_discard_ends_the_same_way(north) -> None:
    north.model.script = [RuntimeError("the page changed")] * 3
    task_id = await north.start(FLOW)
    await north.until(task_id, "paused")
    [card] = north.approvals.pending()
    assert card.source == STOPPED_RUN_SOURCE

    await north.runner.discard(north.record(task_id).run_id)
    await north.settled()

    record = north.record(task_id)
    assert record.status == "cancelled" and record.reason.startswith("Discarded while paused")
    assert (await north.lifecycle(task_id))[-1] == "task_cancelled"
    assert north.approvals.pending() == [] and set(north.tools.ended) == {task_id}


async def test_a_stopped_flow_run_you_resume_goes_on_at_its_step(north) -> None:
    north.model.script = ["answer", *[RuntimeError("the page changed")] * 3]
    task_id = await north.start(FLOW)
    await north.until(task_id, "paused")
    calls = len(north.model.payloads)

    # Resume, on its card or on the Flows page.
    resumed = await north.runner.run("demo", run_id=north.record(task_id).run_id, task_id=task_id, trigger="schedule")

    assert resumed.status == "completed" and len(north.model.payloads) == calls + 1  # only the stopped step
    assert await north.lifecycle(task_id) == ["task_received", "task_paused", "task_resumed", "task_completed"]
    assert north.approvals.pending() == []  # running it again answered the card its stop left


# ── Retries: one rule ─────────────────────────────────────────────────────────


@KINDS
async def test_an_error_that_may_pass_is_retried_and_the_run_completes(north, kind) -> None:
    north.model.script = [RuntimeError("the page changed"), RuntimeError("the page changed")]
    task_id = await north.start(kind)
    await north.until(task_id, "completed")

    first_step = north.model.payloads[0].prompt
    assert [payload.prompt for payload in north.model.payloads[:3]] == [first_step] * 3
    assert [payload.attempt for payload in north.model.payloads[:3]] == [0, 1, 2]
    assert (task_id, "stream_reset") in north.events


@KINDS
async def test_a_run_that_began_to_change_something_is_never_retried(north, kind) -> None:
    class ActsThenFails(Exception):
        pass

    async def acted() -> None:
        await wait_until(lambda: len(north.model.payloads) >= 1, what="the model to be called")
        await north.tasks.mark_side_effect(north.model.payloads[0].task_id)
        gate.set()

    gate = asyncio.Event()
    north.model.script = [gate]
    original = north.model.run

    async def run(payload):
        result = await original(payload)
        if len(north.model.payloads) == 1:
            raise RuntimeError("the page changed")  # the step failed after it began to change something
        return result

    north.model.run = run
    task_id = await north.start(kind)
    await acted()
    await north.until(task_id, "failed" if kind == CHAT else "paused")

    assert len(north.model.payloads) == 1  # one attempt, and no retry: a second would do it all again
    assert north.record(task_id).has_acted


@KINDS
async def test_when_retries_are_used_up_a_chat_task_fails_and_a_flow_run_pauses_at_its_step(north, kind) -> None:
    """The one kind policy: a chat task that cannot go on ends failed; a flow run keeps its place and asks you."""
    north.model.script = [RuntimeError("the page changed")] * 3
    task_id = await north.start(kind)
    await north.until(task_id, "failed", "paused")

    assert len(north.model.payloads) == 3  # three tries, and no more
    if kind == CHAT:
        assert north.status(task_id) == "failed"
        assert (await north.lifecycle(task_id))[-1] == "task_failed"
    else:
        record = north.record(task_id)
        assert (record.status, record.step) == ("paused", 0)
        assert (await north.lifecycle(task_id))[-1] == "task_paused"
        assert [card.source for card in north.approvals.pending()] == [STOPPED_RUN_SOURCE]


# ── Heartbeat, the acted flag and the watchdog ────────────────────────────────


@KINDS
async def test_a_run_that_makes_no_progress_is_stopped_by_the_one_watchdog(north, kind) -> None:
    north.model.script = [asyncio.Event()]
    task_id = await north.start(kind)
    await north.until_called()
    stale = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    with sqlite3.connect(north.home / "runs.db") as conn:
        conn.execute("UPDATE runs SET heartbeat_at = ?", (stale,))

    await watchdog_sweep(north.orchestrator, 3600)
    await north.settled()

    assert task_id not in north.orchestrator.active_task_ids
    if kind == CHAT:
        assert (north.status(task_id), (await north.lifecycle(task_id))[-1]) == ("failed", "task_stuck")
    else:
        assert (north.status(task_id), (await north.lifecycle(task_id))[-1]) == ("paused", "task_paused")
        assert "No progress" in north.record(task_id).reason


@KINDS
async def test_a_run_that_works_keeps_its_heartbeat_and_is_left_alone(north, kind) -> None:
    north.model.script = [asyncio.Event()]
    task_id = await north.start(kind)
    await north.until_called()

    await watchdog_sweep(north.orchestrator, 3600)

    assert task_id in north.orchestrator.active_task_ids
    assert (datetime.now(UTC) - datetime.fromisoformat(north.record(task_id).heartbeat_at)).total_seconds() < 60


async def test_a_flow_step_that_waits_for_your_approval_is_never_stopped_as_stuck(north) -> None:
    """A card never times out. The step's card on a run from the Flows page does not carry the task's id."""
    running = asyncio.create_task(north.runner.run("careful", trigger="manual"))
    await wait_until(lambda: north.approvals.pending(), what="the step to ask")
    [card] = north.approvals.pending()
    task_id = next(iter(north.orchestrator.active_task_ids))
    stale = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    with sqlite3.connect(north.home / "runs.db") as conn:
        conn.execute("UPDATE runs SET heartbeat_at = ?", (stale,))

    await watchdog_sweep(north.orchestrator, 3600)

    assert north.status(task_id) == "running" and north.orchestrator.is_waiting_on_you(task_id)
    north.approvals.resolve(card.id, ApprovalDecision.APPROVED)
    assert (await running).status == "completed"
    assert not north.orchestrator.is_waiting_on_you(task_id)


async def test_a_step_you_reject_ends_the_run_and_the_step_never_runs(north) -> None:
    """The run's record keeps the exact ending, "rejected". On the Tasks page it is a task that failed, as before."""
    running = asyncio.create_task(north.runner.run("careful", trigger="manual"))
    await wait_until(lambda: north.approvals.pending(), what="the step to ask")
    [card] = north.approvals.pending()
    task_id = next(iter(north.orchestrator.active_task_ids))

    north.approvals.resolve(card.id, ApprovalDecision.REJECTED)
    run = await running
    await north.settled()

    assert run.status == north.status(task_id) == "rejected"
    assert await north.lifecycle(task_id) == ["task_received", "task_failed"]
    assert north.model.payloads == []  # the step never ran
    assert set(north.tools.ended) == {task_id}


# ── Restart: one rule ─────────────────────────────────────────────────────────


@KINDS
async def test_after_a_restart_a_run_that_had_not_acted_goes_on_by_itself(north, kind) -> None:
    north.model.script = [asyncio.Event()]
    task_id = await north.start(kind)
    await north.until_called()

    await north.restart()
    await north.until(task_id, "completed")

    assert await north.lifecycle(task_id) == ["task_received", "task_resumed", "task_completed"]
    assert north.record(task_id).attempt == 1
    # The work gets the prompt it had: the agent finds the run to continue by it (CODING_STYLE §15.5).
    # A flow step that stopped with an error has a rule of its own for this (tests/unit/flows/test_runner.py).
    assert north.model.payloads[1].prompt == north.model.payloads[0].prompt


@KINDS
async def test_after_a_restart_a_run_that_had_acted_is_never_run_again_by_itself(north, kind) -> None:
    north.model.script = [asyncio.Event()]
    task_id = await north.start(kind)
    await north.until_called()
    await north.tasks.mark_side_effect(task_id)

    await north.restart()
    await north.settled()

    assert len(north.model.payloads) == 1  # not run again
    if kind == CHAT:
        assert (north.status(task_id), (await north.lifecycle(task_id))[-1]) == ("failed", "task_failed")
    else:
        # It keeps its place and asks: you resume it, and the approval layer refuses what it already sent.
        assert (north.status(task_id), (await north.lifecycle(task_id))[-1]) == ("paused", "task_paused")
        assert [card.source for card in north.approvals.pending()] == [STOPPED_RUN_SOURCE]


@KINDS
async def test_after_a_restart_a_run_that_waits_or_is_paused_is_left_alone(north, kind) -> None:
    north.model.script = [_NO_MODEL]
    task_id = await north.start(kind)
    await north.until(task_id, "queued")

    await north.restart()

    assert north.status(task_id) == "queued" and len(north.model.payloads) == 1


@KINDS
async def test_a_run_that_keeps_stopping_north_is_not_run_again_for_ever(north, kind) -> None:
    north.model.script = [asyncio.Event()]
    task_id = await north.start(kind)
    await north.until_called()
    north.runs.set_status(north.record(task_id).run_id, "running", attempt=MAX_RESUME_ATTEMPTS)

    await north.restart()
    await north.settled()

    assert len(north.model.payloads) == 1
    assert north.status(task_id) == ("failed" if kind == CHAT else "paused")


async def test_with_background_work_off_a_cut_off_flow_run_pauses_and_nothing_is_run_again(north) -> None:
    """Test mode starts no work by itself. A flow run paused there before, and a chat task was left as it was."""
    north.model.script = [asyncio.Event(), asyncio.Event()]
    flow, chat = await north.start(FLOW), await north.start(CHAT)
    await north.until_called(2)
    for task in [*north.orchestrator._active_tasks.values(), *north.background]:
        task.cancel()
    await asyncio.gather(*north.orchestrator._active_tasks.values(), *north.background, return_exceptions=True)
    north.orchestrator._active_tasks.clear()
    north.firings.clear()

    await pause_cut_off_runs(SimpleNamespace(running_task_store=north.tasks), north.orchestrator)
    await north.settled()

    assert (north.status(flow), north.status(chat)) == ("paused", "running")
    assert len(north.model.payloads) == 2


async def test_a_job_that_comes_back_after_a_restart_leaves_its_run_to_the_restart_rule(north) -> None:
    """The job ran its stopped step again, whatever the step had already done."""
    north.model.script = [asyncio.Event()]
    task_id = await north.start(FLOW)
    await north.until_called()
    await north.tasks.mark_side_effect(task_id)
    await north.restart()

    result = await RunFlowTool(north.runner).run_scheduled("demo", task_id)  # the job is dispatched again

    assert not result.success and result.data["status"] == "paused"
    assert len(north.model.payloads) == 1


# ── The run ended: cleanup, cards, learning, cost, the stream ─────────────────


@KINDS
async def test_a_run_that_ends_cleans_up_reports_its_cost_and_is_learned_from(north, kind) -> None:
    gate = asyncio.Event()
    north.model.script = [gate]
    task_id = await north.start(kind)
    await north.until_called()
    north.costs.spent[task_id] = 0.25
    north.approvals.add(_card(task_id))
    gate.set()
    await north.until(task_id, "completed")

    ending = next(row for row in await north.rows(task_id) if row.action == "task_completed")
    assert ending.cost_usd == 0.25  # the total cost, on the ending row
    assert north.record(task_id).cost_usd == 0.25
    assert set(north.tools.ended) == {task_id}  # browser tabs and the like are closed
    assert [card for card in north.approvals.pending() if card.task_id == task_id] == []  # cards released
    assert north.ended == [task_id]  # task notes and skill learning are told
    assert north.learning.runs == 1  # and what you said is learned from at once
    assert (task_id, "task_completed") in north.events  # the ending stream event
    assert north.costs.spent == {}


@KINDS
async def test_a_run_shows_its_steps_on_the_stream(north, kind) -> None:
    task_id = await north.start(kind)
    await north.until(task_id, "completed")

    events = [event for task, event in north.events if task == task_id]
    assert "agent_started" in events and "agent_completed" in events and events.index("task_completed") > 0


# ── A message sent while the run works ────────────────────────────────────────


@KINDS
async def test_a_message_you_send_while_a_run_works_reaches_it(north, kind) -> None:
    gate = asyncio.Event()
    north.model.script = ["answer", gate] if kind == FLOW else [gate]
    task_id = await north.start(kind)
    await north.until_called(2 if kind == FLOW else 1)

    assert await north.orchestrator.send_message(task_id, "use the short form")
    gate.set()
    await north.until(task_id, "completed")

    assert "user_message" in [row.action for row in await north.rows(task_id)]
    if kind == CHAT:
        # North had answered: it runs once more, in the same task, and is told what is new.
        assert len(north.model.payloads) == 2 and north.model.read == ["use the short form"]
    assert not await north.orchestrator.send_message(task_id, "too late")  # the run has ended


# ── The limit on runs at once: one number ─────────────────────────────────────


async def test_chat_tasks_and_flow_runs_count_against_one_limit(north) -> None:
    gate = asyncio.Event()
    north.model.script = [gate] * MAX_CONCURRENT_TASKS
    working = [await north.start(CHAT if index % 2 else FLOW) for index in range(MAX_CONCURRENT_TASKS)]
    await north.until_called(MAX_CONCURRENT_TASKS)

    # A request you send now is refused at once, and you are told: it has no record yet.
    with pytest.raises(TaskCapacityError):
        await north.start(CHAT)
    # A firing has its record, so it is not dropped: it waits in the queue for room.
    late = await RunFlowTool(north.runner).run_scheduled("demo", "job-late")
    assert late.success and north.status("job-late") == "queued"
    assert north.record("job-late").reason.startswith("Waiting for room")
    assert await north.lifecycle("job-late") == ["task_received", "task_queued"]

    gate.set()
    for task_id in working:
        await north.until(task_id, "completed")
    await north.wake()
    await north.until("job-late", "completed")
    assert await north.lifecycle("job-late") == ["task_received", "task_queued", "task_retrying", "task_completed"]


# ── What stays a kind's own ───────────────────────────────────────────────────


async def test_the_goal_check_is_the_chat_requests_own(north) -> None:
    """A request that acts outside north is checked against your goals. A flow's steps were approved with the flow."""
    chat = (await north.orchestrator.submit_task(TaskRequest(prompt="pay the invoice"))).task_id
    flow = await north.start(FLOW)
    await north.until(chat, "completed")
    await north.until(flow, "completed")

    assert north.goal_check.checked == [chat]


async def test_a_scheduled_flow_run_tells_you_how_it_ended(north) -> None:
    """Delivery stays the flow's own: nobody watches a schedule, so its result is brought to you."""
    finished = await north.start(FLOW)
    await north.until(finished, "completed")
    north.model.script = [RuntimeError("the page changed")] * 3
    stopped = await north.start(FLOW)
    await north.until(stopped, "paused")

    assert [notice.title for notice in north.notices.waiting()] == ["demo is ready"]
    [card] = north.approvals.pending()
    assert (card.task_id, card.source, card.options) == (stopped, STOPPED_RUN_SOURCE, ["Resume", "Discard"])


async def test_norths_own_upkeep_leaves_no_task_rows_unless_it_stops(north) -> None:
    quiet = await north.start(FLOW, upkeep=True)
    await north.until(quiet, "completed")
    assert await north.rows(quiet) == []
    assert north.ended == []  # nothing to learn from 300 housekeeping runs a week

    north.model.script = [RuntimeError("disk full")] * 3
    stopped = await north.start(FLOW, upkeep=True)
    await north.until(stopped, "paused")
    assert await north.lifecycle(stopped) == ["task_received", "task_paused"]  # recorded from the stop on

    north.model.script = []
    await north.runner.start_again(north.record(stopped).run_id)
    await north.until(stopped, "completed")
    assert await north.lifecycle(stopped) == ["task_received", "task_paused", "task_resumed", "task_completed"]


async def test_a_flow_run_that_is_a_step_of_a_task_only_keeps_its_own_record(north) -> None:
    """A test run an agent starts works under its task. That task's lifecycle covers it."""
    run = await north.runner.run("demo", task_id="t-outer", trigger="test", test_mode=True)

    assert (run.status, north.runs.get(run.run_id).owns_task) == ("completed", False)
    assert await north.rows("t-outer") == []
    assert north.tools.ended == [] and north.ended == []


async def test_a_step_cut_off_inside_a_task_pauses_where_it_was(north) -> None:
    north.flows.create(run_id="nested", flow_name="demo", task_id="t-outer", trigger="test", test_mode=True)

    await north.restart()

    nested = north.flows.get("nested")
    assert (nested.status, nested.error) == ("paused", "North stopped during this step. Resume to run it again.")


async def test_a_run_started_on_the_flows_page_is_a_task_of_its_own(north) -> None:
    run = await north.runner.run("demo", trigger="manual")
    own = await north.runner.run("upkeep", trigger="manual")
    await north.settled()

    rows = await north.rows(f"flow:{run.run_id}")
    assert [row.action for row in rows if (row.action or "").startswith("task_")] == ["task_received", "task_completed"]
    assert rows[0].input == "demo: flow run"
    # North's own flow is quiet only when its schedule runs it: you started this one, so it is recorded.
    assert await north.lifecycle(f"flow:{own.run_id}") == ["task_received", "task_completed"]
    assert north.notices.waiting() == []  # you were watching: nothing is announced


async def test_a_step_that_fails_its_checks_says_so_on_the_task_before_it_runs_again(north, tmp_path) -> None:
    """The second run of a step looked like the same work done twice. The row is the flow's own note."""
    agent = SavingAgent(tmp_path / "2026-10-17.md", saves_on=2)
    north.runner._agents = FakeAgents(agent)
    _checked_skill(north.runner._skills)

    run = await north.runner.run("demo", trigger="manual")
    await north.settled()

    assert run.status == "completed"
    notes = [row for row in await north.rows(f"flow:{run.run_id}") if row.action == "step_checks_failed"]
    assert [(note.input, note.source) for note in notes] == [("first", LedgerSource.FLOW)]
    assert "was not saved, or is empty" in notes[0].output


async def test_a_quiet_run_whose_step_runs_again_still_leaves_no_rows(north, tmp_path) -> None:
    agent = SavingAgent(tmp_path / "2026-10-17.md", saves_on=2)
    north.runner._agents = FakeAgents(agent)
    _checked_skill(north.runner._skills)

    result = await RunFlowTool(north.runner).run_scheduled("upkeep", "job-quiet")
    await north.settled()

    assert result.success and len(agent.payloads) == 2
    assert await north.rows("job-quiet") == []


# ── Schedules keep firing ─────────────────────────────────────────────────────


async def test_a_schedules_job_still_runs_its_flow_and_ends_with_it(north, tmp_path) -> None:
    """The scheduler makes a job, the job processor runs it, and the job's task is the flow run."""
    processor = SQLiteJobProcessor(tmp_path / "jobs.db")
    firing = Job(
        job_id="firing-1",
        type=JobType.CRON,
        agent="north",
        task="demo",
        payload={"flow": "demo"},
        scheduled_at=datetime.now(UTC),
    )
    await processor.enqueue(firing)

    async def dispatch(job: Job) -> None:  # what `orchestrator/app.py` does with a job
        result = await RunFlowTool(north.runner).run_scheduled("demo", job.job_id)
        assert result.success

    job = await processor.claim_next()
    await processor._run_job(job, dispatch)
    await north.settled()

    assert (await processor.get(job.job_id)).status.value == "completed"
    assert north.status(job.job_id) == "completed"
    assert await north.lifecycle(job.job_id) == ["task_received", "task_completed"]
    assert [notice.title for notice in north.notices.waiting()] == ["demo is ready"]


# ── An older install: its runs go on under the one lifecycle ─────────────────


async def test_runs_stopped_before_the_upgrade_go_on_under_the_one_lifecycle(upgraded) -> None:
    north = upgraded
    # A flow run and a chat task that waited for a model: the one queue starts both.
    await north.wake()
    await north.until("job-2", "completed")
    await north.until("task_queued", "completed")
    assert north.flows.get("waiting-run").current_step == 2

    # A flow run paused at its second step: you resume it, and only that step runs.
    calls = len(north.model.payloads)
    await north.runner.start_again("paused-run")
    await north.until("job-1", "completed")
    assert len(north.model.payloads) == calls + 1
    assert "Write the briefing." in north.model.payloads[-1].prompt

    # A chat task you had paused: you resume it.
    assert await north.orchestrator.resume_paused_task("task_paused")
    await north.until("task_paused", "completed")


async def test_runs_stopped_before_the_upgrade_can_be_discarded(upgraded) -> None:
    north = upgraded

    await north.runner.discard("paused-run")
    await north.runner.discard("waiting-run")
    assert await north.orchestrator.cancel_task("task_paused")
    await north.settled()

    assert [north.status(task) for task in ("job-1", "job-2", "task_paused")] == ["cancelled"] * 3


async def test_runs_the_upgrade_cut_off_are_decided_by_the_one_restart_rule(upgraded) -> None:
    """They were running when the older north stopped, weeks ago: too long ago to go on unasked."""
    north = upgraded

    await north.restart()
    await north.settled()

    assert north.model.payloads == []
    assert (north.status("job-4"), north.status("task_running")) == ("paused", "failed")  # each as its kind does
    assert [card.task_id for card in north.approvals.pending() if card.source == STOPPED_RUN_SOURCE] == [
        "job-1",
        "job-4",
    ]


# ── Replay: the same record, apart from the kind and the position ─────────────


def _shape(run) -> dict[str, Any]:
    """A run-record row without what must differ: ids, times, the kind, what it runs and where it is."""
    return {
        "status": run.status,
        "owns_task": run.owns_task,
        "attempt": run.attempt,
        "has_acted": run.has_acted,
        "waits": "Waiting for a model" in run.reason,
        "ended": bool(run.ended_at),
        "has_heartbeat": bool(run.heartbeat_at),
        "cost_recorded": run.cost_usd is not None,
        "in_flight": run.status in {"running", "retrying", "queued", "paused"},
    }


async def _replay(north: North, kind: str, script: list[Any]) -> list[dict[str, Any]]:
    """Run one scripted run of *kind* and return its record row at each stop."""
    shapes: list[dict[str, Any]] = []
    north.model.script = list(script)
    task_id = await north.start(kind)
    await north.until(task_id, "queued")
    shapes.append(_shape(north.record(task_id)))
    await north.wake()
    await north.until(task_id, "completed")
    shapes.append(_shape(north.record(task_id)))
    return shapes


async def test_a_scripted_chat_task_and_a_scripted_flow_run_leave_the_same_record(north) -> None:
    """The same script for both: the model is missing, then it is back, then the run acts and answers."""
    script = [_NO_MODEL, "act"]

    chat = await _replay(north, CHAT, script)
    flow = await _replay(north, FLOW, script)

    assert chat == flow
    assert chat[0]["status"] == "queued" and chat[1] == {
        "status": "completed",
        "owns_task": True,
        "attempt": 1,
        "has_acted": True,
        "waits": False,
        "ended": True,
        "has_heartbeat": True,
        "cost_recorded": True,
        "in_flight": False,
    }
    kinds = {run.kind: run for run in north.runs.list_runs()}
    # What differs is the kind, what it runs, and the position: a flow run is past its two steps.
    assert (kinds[CHAT].definition, kinds[CHAT].step) == ("", 0)
    assert (kinds[FLOW].definition, kinds[FLOW].step) == ("demo", 2)
