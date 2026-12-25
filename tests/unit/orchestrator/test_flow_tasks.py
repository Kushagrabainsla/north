"""A flow run that is a task of its own gets its name and its ending on the Tasks page.

Only `submit_task` wrote a task's `task_received` and lifecycle rows, and a scheduled
run or a run from the Flows page does not go through it. So 71 of 105 tasks over two
weeks (Dec 2026) showed as "Background task", "Running" forever, though they had ended.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from flows.store import FlowRun, FlowRunStore, dashboard_task_id
from ledger.base import LedgerFilters
from ledger.models import LedgerEntry, LedgerSource
from ledger.sqlite_writer import SQLiteLedgerWriter
from orchestrator.flow_tasks import FlowTaskRecord
from utils.tasks import drain

_HOUSEKEEPING = {"episode-memory"}


async def _settled() -> None:
    """Let the writes the listener scheduled start, then wait for them to land."""
    await asyncio.sleep(0)
    await drain()


async def _rows(ledger: SQLiteLedgerWriter, task_id: str) -> list[LedgerEntry]:
    return await ledger.query(LedgerFilters(task_id=task_id, limit=100, order_asc=True))


@pytest.fixture
async def setup(tmp_path: Path):
    ledger = SQLiteLedgerWriter(tmp_path / "ledger.db")
    record = FlowTaskRecord(ledger, lambda name: name in _HOUSEKEEPING)
    store = FlowRunStore(tmp_path / "flow_runs.db", on_change=record.changed)
    return ledger, record, store


def _end(store: FlowRunStore, run: FlowRun, status: str, error: str = "") -> FlowRun:
    return store.update(run.run_id, status=status, current_step=1, outputs=[], error=error)


async def test_a_scheduled_run_of_your_flow_is_named_and_ends_as_it_ended(setup) -> None:
    ledger, _record, store = setup
    run = store.create(run_id="r1", flow_name="daily-news-briefing", task_id="job1", trigger="schedule")
    store.update(run.run_id, status="running", current_step=1, outputs=[])  # a step: no new row
    _end(store, run, "completed")
    await _settled()

    rows = await _rows(ledger, "job1")
    assert [row.action for row in rows] == ["task_received", "task_completed"]
    assert rows[0].input == "daily-news-briefing: scheduled flow run"
    # Their own source: task notes and learning react to endings with source SYSTEM, and must not run here.
    assert {row.source for row in rows} == {LedgerSource.FLOW}


async def test_a_run_from_the_flows_page_is_a_task_of_its_own(setup) -> None:
    ledger, _record, store = setup
    run = store.create(run_id="abcdef0123456789", flow_name="outreach", task_id=dashboard_task_id("abcdef0123456789"))
    _end(store, run, "rejected", error="You rejected the send.")
    await _settled()

    rows = await _rows(ledger, "flow_abcdef012345")
    assert [row.action for row in rows] == ["task_received", "task_failed"]
    assert rows[1].output == "You rejected the send."


async def test_a_stop_and_a_resume_are_recorded_so_the_list_shows_running_again(setup) -> None:
    ledger, _record, store = setup
    run = store.create(run_id="r2", flow_name="daily-news-briefing", task_id="job2", trigger="schedule")
    _end(store, run, "waiting", error="Waiting for a model")
    store.update(run.run_id, status="running", current_step=1, outputs=[])
    await _settled()

    # A wait for a model is written as the row a chat task writes for it, so both read "queued".
    assert [row.action for row in await _rows(ledger, "job2")] == ["task_received", "task_queued", "task_resumed"]


async def test_a_run_cut_off_by_a_restart_is_recorded_as_paused(setup) -> None:
    ledger, _record, store = setup
    store.create(run_id="r3", flow_name="daily-news-briefing", task_id="job3", trigger="schedule")

    assert store.pause_interrupted() == 1
    await _settled()
    assert [row.action for row in await _rows(ledger, "job3")][-1] == "task_paused"


async def test_norths_housekeeping_that_finishes_and_a_run_inside_a_task_get_no_rows(setup) -> None:
    ledger, _record, store = setup
    upkeep = store.create(run_id="r4", flow_name="episode-memory", task_id="job4", trigger="schedule")
    _end(store, upkeep, "completed")
    store.create(run_id="r5", flow_name="daily-news-briefing", task_id="your-task", trigger="manual")
    await _settled()

    assert await _rows(ledger, "job4") == []  # 300 runs a week of upkeep are not your work
    assert await _rows(ledger, "your-task") == []  # the task that started it is already named


async def test_norths_housekeeping_that_stops_is_recorded_from_the_stop_on(setup) -> None:
    # A nightly check that stopped asked you to resume or discard it, and your answer was its only row:
    # the list showed it as "Background task", running, for good.
    ledger, _record, store = setup
    run = store.create(run_id="r10", flow_name="episode-memory", task_id="job10", trigger="schedule")
    _end(store, run, "paused", error="The nightly check found 7 problems.")
    store.update(run.run_id, status="running", current_step=1, outputs=[])
    _end(store, run, "completed")
    await _settled()

    rows = await _rows(ledger, "job10")
    assert [row.action for row in rows] == ["task_received", "task_paused", "task_resumed", "task_completed"]
    assert rows[0].input == "episode-memory: scheduled flow run"


async def test_a_run_started_by_hand_of_norths_own_flow_is_recorded(setup) -> None:
    ledger, _record, store = setup
    store.create(run_id="r6", flow_name="episode-memory", task_id=dashboard_task_id("r6"), trigger="test")
    await _settled()

    assert [row.input for row in await _rows(ledger, dashboard_task_id("r6"))] == ["episode-memory: test of a flow"]


async def test_old_runs_get_their_rows_once(tmp_path: Path) -> None:
    ledger = SQLiteLedgerWriter(tmp_path / "ledger.db")
    old = FlowRunStore(tmp_path / "flow_runs.db")  # before the recorder existed: no listener
    run = old.create(run_id="r7", flow_name="frontier-lab-linkedin-outreach", task_id="job7", trigger="schedule")
    old.update(run.run_id, status="completed", current_step=2, outputs=[])
    call_at = datetime(2026, 12, 8, 17, 0, 5, tzinfo=UTC)
    await ledger.write(
        LedgerEntry(
            id="c1", timestamp=call_at, source=LedgerSource.INFERENCE_ROUTER, task_id="job7", action="inference_call"
        )
    )
    record = FlowTaskRecord(ledger, lambda _name: False)

    assert await record.fill_missing(old) == 2
    assert await record.fill_missing(old) == 0

    rows = await _rows(ledger, "job7")
    assert [row.action for row in rows] == ["task_received", "inference_call", "task_completed"]
    assert rows[0].input == "frontier-lab-linkedin-outreach: scheduled flow run"


async def test_a_task_with_two_runs_ends_as_its_latest_run_did(tmp_path: Path) -> None:
    # A job north restarted can have two runs. Each wrote its own ending, so every fill flipped the task between them.
    ledger = SQLiteLedgerWriter(tmp_path / "ledger.db")
    old = FlowRunStore(tmp_path / "flow_runs.db")
    first = old.create(run_id="r8", flow_name="daily-news-briefing", task_id="job8", trigger="schedule")
    old.update(first.run_id, status="cancelled", current_step=0, outputs=[])
    await asyncio.sleep(0.01)  # the second run starts later
    second = old.create(run_id="r9", flow_name="daily-news-briefing", task_id="job8", trigger="schedule")
    old.update(second.run_id, status="completed", current_step=2, outputs=[])
    record = FlowTaskRecord(ledger, lambda _name: False)

    assert await record.fill_missing(old) == 2
    assert await record.fill_missing(old) == 0
    assert [row.action for row in await _rows(ledger, "job8")] == ["task_received", "task_completed"]


async def test_a_step_that_runs_again_says_why_under_the_run_that_failed(setup) -> None:
    """The task page showed a second agent run doing the same work, and nothing said why."""
    ledger, record, store = setup
    run = store.create(run_id="r11", flow_name="daily-research-briefing", task_id="job11", trigger="schedule")

    await record.step_rerun(run, "compile", ["2611.41761 was already in an earlier briefing"], "agent-run-1")

    row = (await _rows(ledger, "job11"))[-1]
    assert row.action == "step_checks_failed"
    assert row.run_id == "agent-run-1"
    assert row.source == LedgerSource.FLOW
    assert row.output == "compile failed 1 check, so it runs again:\n- 2611.41761 was already in an earlier briefing"


async def test_norths_housekeeping_that_runs_a_step_again_gets_no_row(setup) -> None:
    ledger, record, store = setup
    run = store.create(run_id="r12", flow_name="episode-memory", task_id="job12", trigger="schedule")

    await record.step_rerun(run, "notes", ["no notes"], "agent-run-2")

    assert await _rows(ledger, "job12") == []


async def test_a_step_that_ran_again_before_this_record_existed_gets_its_row_once(tmp_path: Path) -> None:
    """13 old runs reran a step; the second run's prompt says what failed, so the row is written from it."""
    from types import SimpleNamespace

    from orchestrator.agent_runs import AgentRunStore

    ledger = SQLiteLedgerWriter(tmp_path / "ledger.db")
    old = FlowRunStore(tmp_path / "flow_runs.db")
    run = old.create(run_id="r13", flow_name="daily-research-briefing", task_id="job13", trigger="schedule")
    old.update(run.run_id, status="completed", current_step=1, outputs=[])
    agent_runs = AgentRunStore(tmp_path / "tasks.db")
    header = "Execute flow 'daily-research-briefing', step 'compile', using research-paper-briefing.\n\n"
    retry = (
        "Your last attempt at this step failed these checks:\n- 2612.06276 was already in an earlier briefing\n"
        "- if the work is done, do not redo it: end with only the JSON object the output names\n"
        "Fix exactly these problems."
    )
    for run_id, prompt in (("agent-1", header + "Step instructions:"), ("agent-2", header + retry)):
        payload = SimpleNamespace(
            run_id=run_id,
            task_id="job13",
            parent_run_id=None,
            attempt=0,
            prompt=prompt,
            workspace="",
            delegation_depth=0,
        )
        await agent_runs.start(payload, "north")
        await asyncio.sleep(0.001)  # runs are listed by when they started
    record = FlowTaskRecord(ledger, lambda _name: False)

    assert await record.fill_missing(old, agent_runs) == 3
    assert await record.fill_missing(old, agent_runs) == 0
    rerun = next(row for row in await _rows(ledger, "job13") if row.action == "step_checks_failed")
    assert rerun.run_id == "agent-1"
    assert rerun.output == "compile failed 1 check, so it runs again:\n- 2612.06276 was already in an earlier briefing"
