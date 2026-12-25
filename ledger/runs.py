"""The one durable record of a run.

A run is one piece of work north does. A chat request is a run with one free
agent step. A flow run is a run with ordered steps. A schedule's firing and a
webhook start the same kind of run. Each has one row here, written before its
work starts and kept when it ends.

Chat tasks were recorded in `running_tasks.db`, and their row was deleted at the
end. Flow runs were recorded in `flow_runs.db`, with their own status names and
no heartbeat. So the two could not share a wait, a watchdog or a restart rule
(issue #181, problem 5). `RunStore` holds both, in `runs.db`, and
`import_legacy` copies the rows of the two older files in once.

The store holds data and guards transitions. It runs nothing.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ledger.status import ENDED, LIVE, TaskStatus
from utils.db import open_db_connection

logger = logging.getLogger(__name__)

CHAT = "chat"
FLOW = "flow"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id       TEXT PRIMARY KEY,
    task_id      TEXT NOT NULL DEFAULT '',
    kind         TEXT NOT NULL,
    definition   TEXT NOT NULL DEFAULT '',
    fingerprint  TEXT NOT NULL DEFAULT '',
    trigger      TEXT NOT NULL DEFAULT '',
    test_mode    INTEGER NOT NULL DEFAULT 0,
    owns_task    INTEGER NOT NULL DEFAULT 1,
    agent        TEXT NOT NULL DEFAULT '',
    input_json   TEXT NOT NULL DEFAULT '{}',
    status       TEXT NOT NULL,
    reason       TEXT NOT NULL DEFAULT '',
    step         INTEGER NOT NULL DEFAULT 0,
    outputs_json TEXT NOT NULL DEFAULT '[]',
    attempt      INTEGER NOT NULL DEFAULT 0,
    acted        INTEGER NOT NULL DEFAULT 0,
    cost_usd     REAL,
    result       TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL DEFAULT '',
    updated_at   TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL DEFAULT '',
    ended_at     TEXT NOT NULL DEFAULT '',
    domain       TEXT NOT NULL DEFAULT 'general',
    description  TEXT NOT NULL DEFAULT ''
)
"""
_INDEXES = (
    "CREATE INDEX IF NOT EXISTS runs_task ON runs (task_id)",
    "CREATE INDEX IF NOT EXISTS runs_status ON runs (status)",
    "CREATE INDEX IF NOT EXISTS runs_definition ON runs (kind, definition)",
)
# Which older files were copied in, so a copy never runs twice.
_IMPORTS = "CREATE TABLE IF NOT EXISTS imported (source TEXT PRIMARY KEY, at TEXT NOT NULL)"

_LIVE_SQL = ",".join(f"'{status.value}'" for status in sorted(LIVE))
_ENDED_SQL = ",".join(f"'{status.value}'" for status in sorted(ENDED))
# A flow run that waited for a model was "waiting". A chat task in the same state was "queued".
_OLDER_NAMES = {"waiting": TaskStatus.QUEUED.value}

# Told each time a run starts or changes status: the run after the change, and its status before ("" for a new run).
RunChanged = Callable[["Run", str], None]


@dataclass(frozen=True)
class Run:
    """One run, as recorded."""

    run_id: str
    kind: str
    status: str
    # The task its steps work under. A chat run's is its own id. A flow run an agent starts has its task's.
    task_id: str = ""
    # What it runs: a flow's name. Empty for a chat run, which has no definition.
    definition: str = ""
    fingerprint: str = ""
    # What began it: "schedule", "manual" or "test" for a flow run; the request's source for a chat run.
    trigger: str = ""
    test_mode: bool = False
    # Whether the run is a task of its own, not a step of a task that started it.
    owns_task: bool = True
    agent: str = ""
    input: dict[str, Any] = field(default_factory=dict)
    # Why it stopped, or how it ended.
    reason: str = ""
    # Position: the step it is on, and what the steps before it gave.
    step: int = 0
    outputs: list[dict[str, Any]] = field(default_factory=list)
    attempt: int = 0
    # How many times it began to change something. More than none, and it is never run again by itself.
    acted: int = 0
    cost_usd: float | None = None
    result: str = ""
    created_at: str = ""
    updated_at: str = ""
    heartbeat_at: str = ""
    ended_at: str = ""
    domain: str = "general"
    description: str = ""

    @property
    def has_acted(self) -> bool:
        return self.acted > 0

    @property
    def work_task_id(self) -> str:
        """The task id its steps work under: its task's, or ``flow:<run id>`` when it was given none."""
        return self.task_id or f"flow:{self.run_id}"


@dataclass(frozen=True)
class RunOutcome:
    """How a run's work stopped, as its kind tells the one lifecycle.

    The kind (a flow's steps) says what happened. The lifecycle writes the status,
    the ledger rows and the events, and does the waiting, the cleanup and the learning.
    """

    # completed, queued (a missing model, network or credit), paused (it needs you), rejected or failed.
    status: str
    reason: str = ""
    # The missing resource, when the status is queued.
    waits_for: str = ""
    error_type: str = ""


class RunStore:
    """SQLite-backed record of every run. Methods are synchronous; callers off-load them."""

    def __init__(self, path: Path, on_change: RunChanged | None = None) -> None:
        self._path = Path(path)
        self._listeners: list[RunChanged] = [on_change] if on_change is not None else []
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with open_db_connection(self._path) as conn:
            conn.execute(_SCHEMA)
            conn.execute(_IMPORTS)
            for index in _INDEXES:
                conn.execute(index)

    def when_changed(self, listener: RunChanged) -> None:
        """Tell *listener* of each start and each change of status."""
        self._listeners.append(listener)

    def _changed(self, run: Run, before: str) -> None:
        if run.status == before:
            return
        for listener in self._listeners:
            try:
                listener(run, before)
            except Exception:
                logger.warning("A listener failed on run %s", run.run_id, exc_info=True)

    # ------------------------------------------------------------------ writing

    def open(
        self,
        *,
        run_id: str,
        kind: str,
        task_id: str = "",
        definition: str = "",
        fingerprint: str = "",
        trigger: str = "",
        test_mode: bool = False,
        owns_task: bool = True,
        agent: str = "",
        input: dict[str, Any] | None = None,
        attempt: int = 0,
        domain: str = "general",
    ) -> Run:
        """Record a run as running, before its work starts.

        A run opened again (a task resumed under its id) keeps when it began, its
        position and whether it acted; its request, attempt and heartbeat are new.
        """
        now = _now()
        before = self.get(run_id)
        with open_db_connection(self._path) as conn:
            conn.execute(
                """
                INSERT INTO runs
                    (run_id, task_id, kind, definition, fingerprint, trigger, test_mode, owns_task, agent,
                     input_json, status, attempt, created_at, updated_at, heartbeat_at, domain)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    input_json=excluded.input_json,
                    trigger=excluded.trigger,
                    attempt=excluded.attempt,
                    status='running',
                    reason='',
                    ended_at='',
                    updated_at=excluded.updated_at,
                    heartbeat_at=excluded.heartbeat_at,
                    domain=excluded.domain
                """,
                (
                    run_id,
                    task_id,
                    kind,
                    definition,
                    fingerprint,
                    trigger,
                    int(test_mode),
                    int(owns_task),
                    agent,
                    json.dumps(input or {}),
                    attempt,
                    now,
                    now,
                    now,
                    domain,
                ),
            )
        run = self.get(run_id)
        if run is None:  # pragma: no cover - the row was just written
            raise KeyError(f"Unknown run: {run_id}")
        self._changed(run, before.status if before is not None else "")
        return run

    def set_status(
        self,
        run_id: str,
        status: str,
        *,
        expect: Iterable[str] | None = None,
        reason: str | None = None,
        attempt: int | None = None,
        step: int | None = None,
        outputs: list[dict[str, Any]] | None = None,
        result: str | None = None,
        cost_usd: float | None = None,
    ) -> Run | None:
        """Move a run to *status*; None when it is unknown or not in one of *expect*.

        The one place a status is written. An ending also sets when it ended.
        """
        status = TaskStatus(_OLDER_NAMES.get(status, status)).value
        before = self.get(run_id)
        if before is None or (expect is not None and before.status not in set(expect)):
            return None
        now = _now()
        sets = ["status = ?", "updated_at = ?", "heartbeat_at = ?", "ended_at = ?"]
        values: list[Any] = [status, now, now, now if TaskStatus(status).has_ended else ""]
        for column, value in (
            ("reason", reason),
            ("attempt", attempt),
            ("step", step),
            ("outputs_json", json.dumps(outputs) if outputs is not None else None),
            ("result", result),
            ("cost_usd", cost_usd),
        ):
            if value is not None:
                sets.append(f"{column} = ?")
                values.append(value)
        with open_db_connection(self._path) as conn:
            conn.execute(f"UPDATE runs SET {', '.join(sets)} WHERE run_id = ?", [*values, run_id])
        run = self.get(run_id)
        if run is None:  # pragma: no cover - the row was just read
            return None
        self._changed(run, before.status)
        return run

    def checkpoint(self, run_id: str, *, step: int, outputs: list[dict[str, Any]]) -> Run | None:
        """Record a run's position: the step it is on now, and what the steps before it gave."""
        now = _now()
        with open_db_connection(self._path) as conn:
            conn.execute(
                "UPDATE runs SET step = ?, outputs_json = ?, updated_at = ?, heartbeat_at = ? WHERE run_id = ?",
                (step, json.dumps(outputs), now, now, run_id),
            )
        return self.get(run_id)

    def heartbeat(self, task_id: str) -> None:
        """Say that the live runs of *task_id* are making progress."""
        clause, params = _of_task(task_id)
        with open_db_connection(self._path) as conn:
            conn.execute(
                f"UPDATE runs SET heartbeat_at = ? WHERE {clause} AND status IN ({_LIVE_SQL})", (_now(), *params)
            )

    def mark_acted(self, task_id: str) -> None:
        """Say that the live runs of *task_id* began to change something."""
        clause, params = _of_task(task_id)
        with open_db_connection(self._path) as conn:
            conn.execute(f"UPDATE runs SET acted = acted + 1 WHERE {clause} AND status IN ({_LIVE_SQL})", params)

    def end_for_task(self, task_id: str, status: str, reason: str, *, only_working: bool = False) -> list[Run]:
        """End every live run of *task_id*; return them as they are now."""
        ended: list[Run] = []
        for run in self.list_for_task(task_id):
            if only_working and not TaskStatus(run.status).is_working:
                continue
            after = self.set_status(run.run_id, status, expect=[run.status], reason=reason)
            if after is not None:
                ended.append(after)
        return ended

    def describe(self, task_id: str, description: str) -> None:
        clause, params = _of_task(task_id)
        with open_db_connection(self._path) as conn:
            conn.execute(f"UPDATE runs SET description = ? WHERE {clause}", (description, *params))

    def prune(self, before: datetime, *, kind: str | None = None) -> int:
        """Delete ended runs last touched before *before*; returns how many.

        A run that is running, queued or paused is never pruned: it can go on,
        and its row is the only copy of its progress.
        """
        query = f"DELETE FROM runs WHERE updated_at < ? AND status IN ({_ENDED_SQL})"
        params: list[Any] = [before.isoformat()]
        if kind is not None:
            query += " AND kind = ?"
            params.append(kind)
        with open_db_connection(self._path) as conn:
            return conn.execute(query, params).rowcount

    def remove_definition(self, kind: str, definition: str) -> int:
        """Delete every run of *definition*, which is gone; returns how many."""
        with open_db_connection(self._path) as conn:
            return conn.execute("DELETE FROM runs WHERE kind = ? AND definition = ?", (kind, definition)).rowcount

    def forget(self, run_id: str) -> None:
        """Delete one run's row."""
        with open_db_connection(self._path) as conn:
            conn.execute("DELETE FROM runs WHERE run_id = ?", (run_id,))

    # ------------------------------------------------------------------ reading

    def get(self, run_id: str) -> Run | None:
        with open_db_connection(self._path) as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return _from_row(row) if row is not None else None

    def task_run(self, task_id: str, *, live_only: bool = True) -> Run | None:
        """The run that is the task *task_id*: the latest one that owns it."""
        if not task_id:
            return None
        clause, params = _of_task(task_id)
        query = f"SELECT * FROM runs WHERE {clause} AND owns_task = 1"
        if live_only:
            query += f" AND status IN ({_LIVE_SQL})"
        with open_db_connection(self._path) as conn:
            row = conn.execute(query + " ORDER BY created_at DESC LIMIT 1", params).fetchone()
        return _from_row(row) if row is not None else None

    def list_for_task(self, task_id: str, *, live_only: bool = True) -> list[Run]:
        """Every run that works under *task_id*, newest first: the task's own, and those it started."""
        if not task_id:
            return []
        clause, params = _of_task(task_id)
        query = f"SELECT * FROM runs WHERE {clause}"
        if live_only:
            query += f" AND status IN ({_LIVE_SQL})"
        with open_db_connection(self._path) as conn:
            rows = conn.execute(query + " ORDER BY created_at DESC", params).fetchall()
        return [_from_row(row) for row in rows]

    def list_runs(
        self,
        *,
        kind: str | None = None,
        definition: str | None = None,
        statuses: Iterable[str] | None = None,
        owning_only: bool = False,
        limit: int | None = None,
        oldest_first: bool = False,
    ) -> list[Run]:
        """Runs by when they began (or were last touched, for a row with no start time)."""
        where: list[str] = []
        params: list[Any] = []
        if kind is not None:
            where.append("kind = ?")
            params.append(kind)
        if definition is not None:
            where.append("definition = ?")
            params.append(definition)
        if statuses is not None:
            wanted = list(statuses)
            where.append(f"status IN ({','.join('?' * len(wanted))})")
            params.extend(wanted)
        if owning_only:
            where.append("owns_task = 1")
        query = "SELECT * FROM runs"
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " ORDER BY CASE WHEN created_at = '' THEN updated_at ELSE created_at END "
        query += "ASC" if oldest_first else "DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        with open_db_connection(self._path) as conn:
            rows = conn.execute(query, params).fetchall()
        return [_from_row(row) for row in rows]

    def definitions_for_tasks(self, kind: str, task_ids: list[str]) -> dict[str, str]:
        """What each of *task_ids* ran, where it ran something of *kind*."""
        if not task_ids:
            return {}
        marks = ",".join("?" * len(task_ids))
        with open_db_connection(self._path) as conn:
            rows = conn.execute(
                f"SELECT task_id, definition FROM runs WHERE kind = ? AND task_id IN ({marks})", [kind, *task_ids]
            ).fetchall()
        return {row["task_id"]: row["definition"] for row in rows}

    # ------------------------------------------------------------------ older installs

    def import_legacy(self, *, flow_runs: Path | None = None, running_tasks: Path | None = None) -> dict[str, int]:
        """Copy the rows of the two older files in, once each; return how many came from each.

        `flow_runs.db` held every flow run and `running_tasks.db` the chat tasks in
        flight. A run paused or queued before the upgrade is here afterwards, so it
        resumes or can be discarded. The older files are left as they are: an older
        north can still read them. A file that was copied is marked, and a row that
        is already here is left alone, so a second start copies nothing.
        """
        copied = {"flow_runs": 0, "running_tasks": 0}
        for source, path, read in (
            ("flow_runs", flow_runs, _legacy_flow_runs),
            ("running_tasks", running_tasks, _legacy_running_tasks),
        ):
            if path is None or not Path(path).exists() or self._was_imported(source):
                continue
            try:
                rows = read(Path(path))
            except sqlite3.Error:
                logger.warning("Could not read %s; its runs were not copied", path, exc_info=True)
                continue
            with open_db_connection(self._path) as conn:
                for row in rows:
                    columns = ", ".join(row)
                    marks = ", ".join("?" * len(row))
                    cursor = conn.execute(
                        f"INSERT OR IGNORE INTO runs ({columns}) VALUES ({marks})", list(row.values())
                    )
                    copied[source] += cursor.rowcount
                conn.execute("INSERT OR IGNORE INTO imported (source, at) VALUES (?, ?)", (source, _now()))
            logger.info("Copied %d run(s) from %s", copied[source], path)
        return copied

    def _was_imported(self, source: str) -> bool:
        with open_db_connection(self._path) as conn:
            return conn.execute("SELECT 1 FROM imported WHERE source = ?", (source,)).fetchone() is not None


def owns_task(*, run_id: str, task_id: str, trigger: str) -> bool:
    """Whether a flow run is a task of its own, not a step of a task that started it.

    A schedule's run is its job's task, and a run from the Flows page gets a task id of its own.
    A run an agent starts inside a task works under that task's id, which the task already names.
    """
    return trigger == "schedule" or not task_id or task_id == f"flow_{run_id[:12]}"


def _of_task(task_id: str) -> tuple[str, tuple[str, str]]:
    """The WHERE clause for the runs that work under *task_id*, and its parameters.

    A run given no task works as ``flow:<run id>``, and a chat run's id is its task's.
    """
    return "(task_id = ? OR run_id = ?)", (task_id, task_id.removeprefix("flow:"))


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _from_row(row: sqlite3.Row) -> Run:
    return Run(
        run_id=row["run_id"],
        kind=row["kind"],
        status=row["status"],
        task_id=row["task_id"],
        definition=row["definition"],
        fingerprint=row["fingerprint"],
        trigger=row["trigger"],
        test_mode=bool(row["test_mode"]),
        owns_task=bool(row["owns_task"]),
        agent=row["agent"],
        input=json.loads(row["input_json"] or "{}"),
        reason=row["reason"],
        step=row["step"],
        outputs=json.loads(row["outputs_json"] or "[]"),
        attempt=row["attempt"],
        acted=row["acted"],
        cost_usd=row["cost_usd"],
        result=row["result"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        heartbeat_at=row["heartbeat_at"],
        ended_at=row["ended_at"],
        domain=row["domain"],
        description=row["description"],
    )


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _legacy_flow_runs(path: Path) -> list[dict[str, Any]]:
    """The rows of an older `flow_runs.db`, as rows of `runs`. Columns an older schema lacks read as empty."""
    with open_db_connection(path) as conn:
        if "flow_runs" not in {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}:
            return []
        has = _columns(conn, "flow_runs")
        rows = conn.execute("SELECT * FROM flow_runs").fetchall()
    runs: list[dict[str, Any]] = []
    for row in rows:

        def value(column: str, default: Any = "", row: sqlite3.Row = row) -> Any:
            return row[column] if column in has else default

        status = _OLDER_NAMES.get(row["status"], row["status"])
        if status not in TaskStatus:
            status = TaskStatus.FAILED.value
        trigger = value("trigger")
        updated = row["updated_at"]
        runs.append(
            {
                "run_id": row["run_id"],
                "task_id": value("task_id"),
                "kind": FLOW,
                "definition": row["flow_name"],
                "fingerprint": value("flow_fingerprint"),
                "trigger": trigger,
                "test_mode": int(value("test_mode", 0) or 0),
                "owns_task": int(owns_task(run_id=row["run_id"], task_id=value("task_id"), trigger=trigger)),
                "agent": value("agent"),
                "input_json": value("inputs_json", "{}") or "{}",
                "status": status,
                "reason": value("error"),
                "step": value("current_step", 0) or 0,
                "outputs_json": value("outputs_json", "[]") or "[]",
                "created_at": value("created_at"),
                "updated_at": updated,
                "heartbeat_at": updated,
                "ended_at": updated if TaskStatus(status).has_ended else "",
            }
        )
    return runs


def _legacy_running_tasks(path: Path) -> list[dict[str, Any]]:
    """The rows of an older `running_tasks.db`, as rows of `runs`. Each was a chat task in flight."""
    with open_db_connection(path) as conn:
        if "running_tasks" not in {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}:
            return []
        has = _columns(conn, "running_tasks")
        rows = conn.execute("SELECT * FROM running_tasks").fetchall()
    runs: list[dict[str, Any]] = []
    for row in rows:

        def value(column: str, default: Any = "", row: sqlite3.Row = row) -> Any:
            return row[column] if column in has else default

        status = value("status", TaskStatus.RUNNING.value) or TaskStatus.RUNNING.value
        if status not in LIVE:
            status = TaskStatus.RUNNING.value
        request = {
            "prompt": row["prompt"],
            "source": row["source"],
            "workspace": value("workspace"),
            "context": value("context"),
        }
        runs.append(
            {
                "run_id": row["task_id"],
                "task_id": row["task_id"],
                "kind": CHAT,
                "trigger": row["source"],
                "owns_task": 1,
                "input_json": json.dumps(request),
                "status": status,
                "attempt": value("attempt", 0) or 0,
                "acted": int(value("has_side_effects", 0) or 0),
                "created_at": row["started_at"],
                "updated_at": row["heartbeat_at"],
                "heartbeat_at": row["heartbeat_at"],
                "domain": value("domain", "general") or "general",
                "description": value("description"),
            }
        )
    return runs
