"""Durable checkpoint storage for flow runs."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Told each time a run starts or changes status: the run after the change, and its status before ("" for a new run).
RunChanged = Callable[["FlowRun", str], None]


@dataclass(frozen=True)
class FlowRun:
    run_id: str
    flow_name: str
    task_id: str
    agent: str
    status: str
    current_step: int
    inputs: dict[str, Any]
    outputs: list[dict[str, Any]]
    flow_fingerprint: str = ""
    test_mode: bool = False
    error: str = ""
    updated_at: str = ""
    # When the run began, and what began it: "schedule", "manual" or "test".
    # Both are empty on runs recorded before history was shown anywhere.
    created_at: str = ""
    trigger: str = ""


def dashboard_task_id(run_id: str) -> str:
    """The task id of a run started on the Flows page."""
    return f"flow_{run_id[:12]}"


def task_of(run: FlowRun) -> str:
    """The task id a run's steps work under: its own, or ``flow:<run id>`` when it was given none."""
    return run.task_id or f"flow:{run.run_id}"


def owns_its_task(run: FlowRun) -> bool:
    """Whether *run* is a task of its own, not a step of a task that started it.

    A schedule's run is its job's task, and a run from the Flows page gets a task id of its own.
    A run an agent starts inside a task works under that task's id, which the task already names.
    """
    return run.trigger == "schedule" or not run.task_id or run.task_id == dashboard_task_id(run.run_id)


class FlowRunStore:
    """SQLite-backed flow checkpoints.

    The store contains only structured step outputs and never executes code.
    Callers decide which values are safe for their flow to persist.

    *on_change* is told each time a run starts or its status changes, whichever
    path changed it: a step, a stop, a resume, a discard or a restart.
    """

    def __init__(self, path: Path, on_change: RunChanged | None = None) -> None:
        self._on_change = on_change
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self._path) as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS flow_runs (
                    run_id TEXT PRIMARY KEY,
                    flow_name TEXT NOT NULL,
                    task_id TEXT NOT NULL DEFAULT '',
                    agent TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    current_step INTEGER NOT NULL DEFAULT 0,
                    inputs_json TEXT NOT NULL DEFAULT '{}',
                    outputs_json TEXT NOT NULL DEFAULT '[]',
                    error TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                )
                """
            )
            existing = {row[1] for row in connection.execute("PRAGMA table_info(flow_runs)")}
            if "flow_fingerprint" not in existing:
                connection.execute("ALTER TABLE flow_runs ADD COLUMN flow_fingerprint TEXT NOT NULL DEFAULT ''")
            if "test_mode" not in existing:
                connection.execute("ALTER TABLE flow_runs ADD COLUMN test_mode INTEGER NOT NULL DEFAULT 0")
            if "created_at" not in existing:
                connection.execute("ALTER TABLE flow_runs ADD COLUMN created_at TEXT NOT NULL DEFAULT ''")
            if "trigger" not in existing:
                connection.execute("ALTER TABLE flow_runs ADD COLUMN trigger TEXT NOT NULL DEFAULT ''")

    def create(
        self,
        *,
        run_id: str,
        flow_name: str,
        task_id: str = "",
        agent: str = "",
        inputs: dict[str, Any] | None = None,
        flow_fingerprint: str = "",
        test_mode: bool = False,
        trigger: str = "",
    ) -> FlowRun:
        now = _now()
        run = FlowRun(
            run_id=run_id,
            flow_name=flow_name,
            task_id=task_id,
            agent=agent,
            status="running",
            current_step=0,
            inputs=inputs or {},
            outputs=[],
            flow_fingerprint=flow_fingerprint,
            test_mode=test_mode,
            updated_at=now,
            created_at=now,
            trigger=trigger,
        )
        with sqlite3.connect(self._path) as connection:
            connection.execute(
                "INSERT INTO flow_runs "
                "(run_id, flow_name, task_id, agent, status, current_step, inputs_json, outputs_json, "
                "flow_fingerprint, test_mode, updated_at, created_at, trigger) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    flow_name,
                    task_id,
                    agent,
                    run.status,
                    0,
                    json.dumps(run.inputs),
                    "[]",
                    flow_fingerprint,
                    int(test_mode),
                    now,
                    now,
                    trigger,
                ),
            )
        self._changed(run, "")
        return run

    def _changed(self, run: FlowRun, before: str) -> None:
        if self._on_change is not None and run.status != before:
            self._on_change(run, before)

    def get(self, run_id: str) -> FlowRun | None:
        with sqlite3.connect(self._path) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute("SELECT * FROM flow_runs WHERE run_id = ?", (run_id,)).fetchone()
        return _from_row(row) if row is not None else None

    def list_runs(self, flow_name: str | None = None, limit: int | None = 50) -> list[FlowRun]:
        """Most recently started runs first, optionally for one flow; every one when *limit* is None.

        Ordered by start time, falling back to the last update for runs that
        predate the start time being recorded.
        """
        query = "SELECT * FROM flow_runs"
        params: list[Any] = []
        if flow_name is not None:
            query += " WHERE flow_name = ?"
            params.append(flow_name)
        query += " ORDER BY CASE WHEN created_at = '' THEN updated_at ELSE created_at END DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        with sqlite3.connect(self._path) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(query, params).fetchall()
        return [_from_row(row) for row in rows]

    def stopped_before(self, before: datetime) -> list[FlowRun]:
        """Scheduled runs paused or waiting, last touched before *before*."""
        with sqlite3.connect(self._path) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT * FROM flow_runs WHERE status IN ('paused', 'waiting') AND trigger = 'schedule' "
                "AND test_mode = 0 AND updated_at < ?",
                (before.isoformat(),),
            ).fetchall()
        return [_from_row(row) for row in rows]

    def flow_of(self, task_id: str) -> str:
        """The flow a step's task id runs for, or "" when it is not a flow step.

        A step runs as its run's task, or as `flow:<run id>` when the run has none (flow_runner.py).
        """
        if task_id.startswith("flow:"):
            run = self.get(task_id.removeprefix("flow:"))
            return run.flow_name if run is not None else ""
        return self.flow_names_for_tasks([task_id]).get(task_id, "") if task_id else ""

    def ending_of(self, task_id: str) -> str | None:
        """How the run that a step's task id belongs to ended, or None: a paused or waiting run can still go on."""
        run = self.get(task_id.removeprefix("flow:")) if task_id.startswith("flow:") else self.latest_for_task(task_id)
        ended = run is not None and run.status in ("completed", "failed", "rejected", "cancelled")
        return run.status if ended else None

    def flow_names_for_tasks(self, task_ids: list[str]) -> dict[str, str]:
        """The flow each of *task_ids* ran for, where one did."""
        if not task_ids:
            return {}
        marks = ",".join("?" * len(task_ids))
        with sqlite3.connect(self._path) as connection:
            rows = connection.execute(
                f"SELECT task_id, flow_name FROM flow_runs WHERE task_id IN ({marks})", task_ids
            ).fetchall()
        return dict(rows)

    def prune(self, before: datetime) -> int:
        """Delete finished runs last touched before *before*; returns how many.

        A run that is still running, paused or waiting is never pruned - it can
        be resumed, so its checkpoint is the only copy of its progress.
        """
        with sqlite3.connect(self._path) as connection:
            cursor = connection.execute(
                "DELETE FROM flow_runs WHERE updated_at < ? "
                "AND status IN ('completed', 'failed', 'rejected', 'cancelled')",
                (before.isoformat(),),
            )
            return cursor.rowcount

    def remove_flow(self, flow_name: str) -> int:
        """Delete every run of *flow_name*, a flow that is gone; returns how many.

        None of them can resume without their flow, and a new flow given the
        same name would otherwise show them as its own history.
        """
        with sqlite3.connect(self._path) as connection:
            return connection.execute("DELETE FROM flow_runs WHERE flow_name = ?", (flow_name,)).rowcount

    def pause_interrupted(self) -> int:
        """Pause runs still recorded as running, at the step they were on; returns how many.

        Run at startup: nothing can be running before the process that would
        run it exists, so a "running" run was cut off by the last shutdown -
        perhaps while a step waited on a card, which does not survive a restart.
        It pauses like any other interrupted step (CODING_STYLE §13.5), so it can
        be resumed there rather than read as failed or as in progress forever.
        """
        with sqlite3.connect(self._path) as connection:
            connection.row_factory = sqlite3.Row
            running = [_from_row(row) for row in connection.execute("SELECT * FROM flow_runs WHERE status = 'running'")]
        for run in running:
            self.update(
                run.run_id,
                status="paused",
                current_step=run.current_step,
                outputs=run.outputs,
                error="North stopped during this step. Resume to run it again.",
            )
        return len(running)

    def latest_for_task(self, task_id: str) -> FlowRun | None:
        """The latest run started for *task_id*, the id a card about the run carries."""
        if not task_id:
            return None
        with sqlite3.connect(self._path) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT * FROM flow_runs WHERE task_id = ? ORDER BY created_at DESC LIMIT 1", (task_id,)
            ).fetchone()
        return _from_row(row) if row is not None else None

    def discard(self, run_id: str, *, reason: str = "Discarded while paused") -> FlowRun:
        """End a paused or waiting run without finishing it, saying why. Its finished steps' outputs stay on record."""
        run = self.get(run_id)
        if run is None:
            raise KeyError(f"Unknown flow run: {run_id}")
        if run.status not in ("paused", "waiting"):
            raise ValueError(f"Only a paused or waiting run can be discarded; this one is {run.status}.")
        return self.update(
            run_id,
            status="cancelled",
            current_step=run.current_step,
            outputs=run.outputs,
            error=f"{reason}: {run.error}" if run.error else f"{reason}.",
        )

    def update(
        self,
        run_id: str,
        *,
        status: str,
        current_step: int,
        outputs: list[dict[str, Any]],
        error: str = "",
    ) -> FlowRun:
        now = _now()
        earlier = self.get(run_id)
        with sqlite3.connect(self._path) as connection:
            connection.execute(
                "UPDATE flow_runs SET status = ?, current_step = ?, outputs_json = ?, error = ?, updated_at = ? "
                "WHERE run_id = ?",
                (status, current_step, json.dumps(outputs), error, now, run_id),
            )
        run = self.get(run_id)
        if run is None or earlier is None:
            raise KeyError(f"Unknown flow run: {run_id}")
        self._changed(run, earlier.status)
        return run


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _from_row(row: sqlite3.Row) -> FlowRun:
    return FlowRun(
        run_id=row["run_id"],
        flow_name=row["flow_name"],
        task_id=row["task_id"],
        agent=row["agent"],
        status=row["status"],
        current_step=row["current_step"],
        inputs=json.loads(row["inputs_json"]),
        outputs=json.loads(row["outputs_json"]),
        flow_fingerprint=row["flow_fingerprint"],
        test_mode=bool(row["test_mode"]),
        error=row["error"],
        updated_at=row["updated_at"],
        created_at=row["created_at"],
        trigger=row["trigger"],
    )
