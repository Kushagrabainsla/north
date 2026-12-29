"""The one run record: a chat task and a flow run are rows of one table (issue #181, step 5.2).

The migration tests build the two older files as older norths wrote them, in every schema
they had, and check that their runs are in the record afterwards and can go on.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from flows import FlowRunStore
from ledger import CHAT, FLOW, LedgerSource, RunStore
from orchestrator.models import TaskRequest
from orchestrator.running_tasks import RunningTaskStore

_AT = "2026-12-01T08:00:00+00:00"

# flow_runs.db as first written, before history, fingerprints and test runs were recorded.
_FLOW_RUNS_FIRST = (
    "CREATE TABLE flow_runs (run_id TEXT PRIMARY KEY, flow_name TEXT NOT NULL, "
    "task_id TEXT NOT NULL DEFAULT '', agent TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, "
    "current_step INTEGER NOT NULL DEFAULT 0, inputs_json TEXT NOT NULL DEFAULT '{}', "
    "outputs_json TEXT NOT NULL DEFAULT '[]', error TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL)"
)
_FLOW_RUNS_LATER = (
    "ALTER TABLE flow_runs ADD COLUMN flow_fingerprint TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE flow_runs ADD COLUMN test_mode INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE flow_runs ADD COLUMN created_at TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE flow_runs ADD COLUMN trigger TEXT NOT NULL DEFAULT ''",
)
# running_tasks.db as first written, before the acted flag, the status and the session columns.
_RUNNING_TASKS_FIRST = (
    "CREATE TABLE running_tasks (task_id TEXT PRIMARY KEY, prompt TEXT NOT NULL, source TEXT NOT NULL, "
    "workspace TEXT NOT NULL DEFAULT '', context TEXT NOT NULL DEFAULT '', attempt INTEGER NOT NULL DEFAULT 0, "
    "started_at TEXT NOT NULL, heartbeat_at TEXT NOT NULL)"
)
_RUNNING_TASKS_LATER = (
    "ALTER TABLE running_tasks ADD COLUMN has_side_effects INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE running_tasks ADD COLUMN status TEXT NOT NULL DEFAULT 'running'",
    "ALTER TABLE running_tasks ADD COLUMN domain TEXT NOT NULL DEFAULT 'general'",
    "ALTER TABLE running_tasks ADD COLUMN description TEXT NOT NULL DEFAULT ''",
)


def _older_install(home: Path, *, latest_schema: bool = True) -> None:
    """Write the two files an older north left, with runs in every state that matters."""
    with sqlite3.connect(home / "flow_runs.db") as conn:
        conn.execute(_FLOW_RUNS_FIRST)
        for statement in _FLOW_RUNS_LATER if latest_schema else ():
            conn.execute(statement)
        rows = [
            ("paused-run", "briefing", "job-1", "paused", 1, '[{"step": "collect"}]', "Step 'write' failed"),
            ("waiting-run", "briefing", "job-2", "waiting", 0, "[]", "Waiting for a model"),
            ("done-run", "briefing", "job-3", "completed", 2, '[{"step": "collect"}, {"step": "write"}]', ""),
            ("cut-off-run", "briefing", "job-4", "running", 1, '[{"step": "collect"}]', ""),
        ]
        for run_id, flow, task, status, step, outputs, error in rows:
            conn.execute(
                "INSERT INTO flow_runs (run_id, flow_name, task_id, status, current_step, inputs_json, outputs_json, "
                "error, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, flow, task, status, step, '{"topic": "ai"}', outputs, error, _AT),
            )
        if latest_schema:
            conn.execute("UPDATE flow_runs SET trigger = 'schedule', created_at = ?, flow_fingerprint = 'f1'", (_AT,))
    with sqlite3.connect(home / "running_tasks.db") as conn:
        conn.execute(_RUNNING_TASKS_FIRST)
        for statement in _RUNNING_TASKS_LATER if latest_schema else ():
            conn.execute(statement)
        for task_id in ("task_paused", "task_queued", "task_running"):
            conn.execute(
                "INSERT INTO running_tasks (task_id, prompt, source, workspace, context, attempt, started_at, "
                "heartbeat_at) VALUES (?, ?, 'webhook', '/work', 'earlier', 2, ?, ?)",
                (task_id, f"do {task_id}", _AT, _AT),
            )
        if latest_schema:
            conn.execute(
                "UPDATE running_tasks SET status = 'paused', has_side_effects = 1 WHERE task_id = 'task_paused'"
            )
            conn.execute("UPDATE running_tasks SET status = 'queued' WHERE task_id = 'task_queued'")


def _older_rows(home: Path) -> list[list[tuple]]:
    rows = []
    for name, table in (("flow_runs.db", "flow_runs"), ("running_tasks.db", "running_tasks")):
        with sqlite3.connect(home / name) as conn:
            rows.append(conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall())
    return rows


def _migrated(home: Path) -> RunStore:
    runs = RunStore(home / "runs.db")
    runs.import_legacy(flow_runs=home / "flow_runs.db", running_tasks=home / "running_tasks.db")
    return runs


async def test_the_runs_of_an_older_install_are_in_the_record_after_the_upgrade(tmp_path: Path) -> None:
    _older_install(tmp_path)

    runs = _migrated(tmp_path)

    flows, tasks = FlowRunStore(runs), RunningTaskStore(runs)
    paused = flows.get("paused-run")
    assert (paused.status, paused.current_step, paused.outputs) == ("paused", 1, [{"step": "collect"}])
    assert (paused.flow_name, paused.task_id, paused.trigger, paused.error) == (
        "briefing",
        "job-1",
        "schedule",
        "Step 'write' failed",
    )
    assert (paused.inputs, paused.flow_fingerprint, paused.created_at) == ({"topic": "ai"}, "f1", _AT)
    # "waiting" was the flow's name for what a chat task called "queued": one name now.
    assert flows.get("waiting-run").status == "queued"
    assert flows.get("done-run").status == "completed"
    assert runs.get("done-run").ended_at == _AT

    task = await tasks.get("task_paused")
    assert (task.status, task.has_side_effects, task.attempt, task.kind) == ("paused", True, 2, CHAT)
    assert task.request == TaskRequest(
        prompt="do task_paused", source=LedgerSource.WEBHOOK, workspace="/work", context="earlier"
    )
    assert task.started_at == datetime.fromisoformat(_AT)
    assert [queued.task_id for queued in await tasks.list_queued() if queued.kind == CHAT] == ["task_queued"]


async def test_a_run_paused_before_the_upgrade_resumes_or_is_discarded(tmp_path: Path) -> None:
    _older_install(tmp_path)
    runs = _migrated(tmp_path)
    flows, tasks = FlowRunStore(runs), RunningTaskStore(runs)

    assert await tasks.mark_running_from_paused("task_paused")
    assert (await tasks.get("task_paused")).status == "running"
    resumed = flows.update("paused-run", status="running", current_step=1, outputs=[{"step": "collect"}])
    assert resumed.status == "running"
    assert flows.discard("waiting-run").status == "cancelled"
    # A scheduled flow run is a task of its own, so the queue that wakes waiting work sees it.
    assert "job-1" in {task.task_id for task in await tasks.list_all() if task.kind == FLOW}


def test_the_upgrade_runs_once_and_leaves_the_older_files(tmp_path: Path) -> None:
    _older_install(tmp_path)
    before = _older_rows(tmp_path)

    runs = _migrated(tmp_path)
    assert runs.set_status("paused-run", "cancelled", reason="Discarded") is not None
    again = RunStore(tmp_path / "runs.db").import_legacy(
        flow_runs=tmp_path / "flow_runs.db", running_tasks=tmp_path / "running_tasks.db"
    )

    assert again == {"flow_runs": 0, "running_tasks": 0}
    # A second start does not bring back what the older file said: the discarded run stays discarded.
    assert RunStore(tmp_path / "runs.db").get("paused-run").status == "cancelled"
    assert len(RunStore(tmp_path / "runs.db").list_runs()) == 7
    assert _older_rows(tmp_path) == before  # an older north can still read its files


async def test_the_first_schemas_of_both_files_upgrade_too(tmp_path: Path) -> None:
    _older_install(tmp_path, latest_schema=False)

    runs = _migrated(tmp_path)

    old = FlowRunStore(runs).get("paused-run")
    assert (old.status, old.trigger, old.created_at, old.test_mode) == ("paused", "", "", False)
    task = await RunningTaskStore(runs).get("task_running")
    assert (task.status, task.has_side_effects, task.domain) == ("running", False, "general")


def test_a_new_install_and_a_broken_older_file_start_clean(tmp_path: Path) -> None:
    assert _migrated(tmp_path).list_runs() == []
    (tmp_path / "flow_runs.db").write_text("not a database")

    assert _migrated(tmp_path).list_runs() == []


async def test_a_chat_task_and_a_flow_run_are_rows_of_one_record(tmp_path: Path) -> None:
    runs = RunStore(tmp_path / "runs.db")
    flows, tasks = FlowRunStore(runs), RunningTaskStore(runs)

    await tasks.mark_running("t1", TaskRequest(prompt="hello"))
    flows.create(run_id="r1", flow_name="briefing", task_id="job-9", trigger="schedule")
    flows.create(run_id="r2", flow_name="briefing", task_id="t1", trigger="test", test_mode=True)

    assert {(run.run_id, run.kind, run.owns_task) for run in runs.list_runs()} == {
        ("t1", CHAT, True),
        ("r1", FLOW, True),
        ("r2", FLOW, False),  # started inside task t1: a step of that task
    }
    # A flow run is not a chat task to the flow view, and a nested run is no task of its own.
    assert flows.get("t1") is None
    assert {task.task_id for task in await tasks.list_all()} == {"t1", "job-9"}


async def test_a_heartbeat_and_the_acted_flag_reach_every_live_run_of_the_task(tmp_path: Path) -> None:
    runs = RunStore(tmp_path / "runs.db")
    flows, tasks = FlowRunStore(runs), RunningTaskStore(runs)
    await tasks.mark_running("t1", TaskRequest(prompt="hello"))
    flows.create(run_id="nested", flow_name="briefing", task_id="t1", trigger="test")
    flows.create(run_id="alone", flow_name="briefing")  # no task: its steps work as flow:alone
    flows.create(run_id="other", flow_name="briefing", task_id="job-9", trigger="schedule")
    stale = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    with sqlite3.connect(tmp_path / "runs.db") as conn:
        conn.execute("UPDATE runs SET heartbeat_at = ?", (stale,))

    await tasks.mark_side_effect("t1")
    await tasks.heartbeat("t1")
    await tasks.mark_side_effect("flow:alone")
    await tasks.heartbeat("flow:alone")

    assert {run.run_id: run.has_acted for run in runs.list_runs()} == {
        "t1": True,
        "nested": True,
        "alone": True,
        "other": False,
    }
    assert flows.get("nested").has_acted
    assert {run.run_id for run in runs.list_runs() if run.heartbeat_at == stale} == {"other"}


async def test_a_task_that_ends_keeps_its_row_with_how_it_ended(tmp_path: Path) -> None:
    runs = RunStore(tmp_path / "runs.db")
    tasks = RunningTaskStore(runs)
    await tasks.mark_running("t1", TaskRequest(prompt="hello"))

    assert await tasks.end("t1", "failed", reason="no route", cost_usd=0.25)

    assert await tasks.get("t1") is None  # no longer in flight
    ended = runs.get("t1")
    assert (ended.status, ended.reason, ended.cost_usd) == ("failed", "no route", 0.25)
    assert ended.ended_at
    assert not await tasks.end("t1", "completed")  # an ending is not rewritten
    assert runs.prune(datetime.now(UTC) + timedelta(seconds=1)) == 1
