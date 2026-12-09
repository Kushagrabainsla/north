"""The task rows of a flow run that is a task of its own: its name, and how it ended.

The Tasks page names a task from its ``task_received`` row and reads its status
from its latest lifecycle row. Only ``Orchestrator.submit_task`` wrote them, and
a scheduled run or a run from the Flows page does not go through it. So 71 of
105 tasks over two weeks (Dec 2026) showed as "Background task", "Running"
forever, though they had ended.

``FlowRunStore`` tells this recorder about every start and status change, by
whatever path, and the recorder writes the rows. ``fill_missing`` writes them
for runs from before, and for any change a write missed.

The rows have their own source (``LedgerSource.FLOW``): task notes and learning
react to endings with source SYSTEM, and a flow run's end starts none of them.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime

from flows.store import FlowRun, FlowRunStore, owns_its_task, task_of
from ledger.base import LedgerFilters, LedgerWriter
from ledger.models import LedgerEntry, LedgerSource, LedgerStatus
from utils.ids import generate_id
from utils.tasks import spawn

logger = logging.getLogger(__name__)

STARTED = "task_received"
RESUMED = "task_resumed"

# A run's status, as the lifecycle row the Tasks page reads. "rejected" is a task that failed,
# not one you cancelled: memory still learns from a run you said no in.
_LIFECYCLE: dict[str, tuple[str, LedgerStatus]] = {
    "completed": ("task_completed", LedgerStatus.COMPLETED),
    "failed": ("task_failed", LedgerStatus.FAILED),
    "rejected": ("task_failed", LedgerStatus.FAILED),
    "cancelled": ("task_cancelled", LedgerStatus.CANCELLED),
    "paused": ("task_paused", LedgerStatus.PENDING),
    "waiting": ("task_paused", LedgerStatus.PENDING),
    "running": (RESUMED, LedgerStatus.PENDING),
}
_LIFECYCLE_ACTIONS = frozenset(action for action, _ in _LIFECYCLE.values())
# How a run stops without finishing: it waits for you, or for a missing resource, or it failed.
_STOPS = frozenset({"paused", "waiting", "failed", "rejected"})
_TRIGGER_WORDS = {"schedule": "scheduled flow run", "test": "test of a flow", "manual": "flow run"}
# Rows read per task to find its start and latest lifecycle row.
_SCAN = 5000


def task_name(run: FlowRun) -> str:
    """How the Tasks page names a run: its flow, and what started it."""
    return f"{run.flow_name}: {_TRIGGER_WORDS.get(run.trigger, 'flow run')}"


class FlowTaskRecord:
    """Writes the task rows of each flow run that is a task of its own.

    North's own scheduled flows (memory upkeep, every hour) are housekeeping, not
    work: about 300 runs a week, so one that finishes gets no rows. One that stops
    asks you to resume or discard it, so from that stop on it is recorded like
    yours. A run of one of them that you started is always recorded.
    """

    def __init__(self, ledger: LedgerWriter, is_housekeeping: Callable[[str], bool]) -> None:
        self._ledger = ledger
        self._is_housekeeping = is_housekeeping
        # Upkeep tasks this process has recorded since they stopped, so their later changes are recorded too.
        self._noted: set[str] = set()
        # The store is told of a change in whichever thread made it; the write runs on this loop.
        self._loop = asyncio.get_running_loop()

    def _is_upkeep(self, run: FlowRun) -> bool:
        return run.trigger == "schedule" and self._is_housekeeping(run.flow_name)

    def changed(self, run: FlowRun, before: str) -> None:
        """``FlowRunStore``'s listener: write the rows for a start or a change of status."""
        if not owns_its_task(run):
            return
        if self._is_upkeep(run):
            entries = self._upkeep_rows(run, before)
        else:
            entries = [_started(run)] if not before else [_lifecycle(run)]
        for entry in entries:
            if entry is not None:
                self._loop.call_soon_threadsafe(
                    lambda entry=entry: spawn(self._ledger.write(entry), name="flow_task_record")
                )

    def _upkeep_rows(self, run: FlowRun, before: str) -> list[LedgerEntry | None]:
        """Nothing until the run stops; then its start and its stop, and every change after."""
        task = task_of(run)
        if task in self._noted or before in _STOPS:
            self._noted.add(task)
            return [_lifecycle(run)]
        if run.status not in _STOPS:
            return []
        self._noted.add(task)
        return [_started(run, at=_parse(run.created_at)), _lifecycle(run)]

    async def fill_missing(self, store: FlowRunStore) -> int:
        """Write the start and end rows that runs on record lack; return how many rows were written.

        Runs from before this recorder existed have none, and a write that failed leaves a gap.
        Idempotent: a run whose rows are there gets nothing. An upkeep run that finished and left
        no trace in the ledger gets none, as it would have when it ran.
        """
        written = 0
        for run in _latest_per_task(await asyncio.to_thread(store.list_runs, None, None)):
            if not owns_its_task(run):
                continue
            rows = await self._ledger.query(LedgerFilters(task_id=task_of(run), limit=_SCAN))
            if self._is_upkeep(run) and run.status == "completed" and not rows:
                continue
            missing = _missing_rows(run, rows)
            for entry in missing:
                await self._ledger.write(entry)
            written += len(missing)
        return written


def _latest_per_task(runs: list[FlowRun]) -> list[FlowRun]:
    """The latest run of each task: a job north restarted can have two runs, and the task ended as the last did.

    *runs* come newest first, as ``FlowRunStore.list_runs`` gives them.
    """
    latest: dict[str, FlowRun] = {}
    for run in runs:
        latest.setdefault(task_of(run), run)
    return list(latest.values())


def _missing_rows(run: FlowRun, rows: list[LedgerEntry]) -> list[LedgerEntry]:
    """The rows *run*'s task lacks, given its ledger *rows* (newest first)."""
    missing: list[LedgerEntry] = []
    if not any(row.action == STARTED for row in rows):
        first = min((row.timestamp for row in rows), default=None)
        missing.append(_started(run, at=_earliest(run.created_at, first)))
    latest = next((row.action for row in rows if row.action in _LIFECYCLE_ACTIONS), None)
    ending = _lifecycle(run, at=_parse(run.updated_at))
    if ending is not None and ending.action != RESUMED and latest != ending.action:
        missing.append(ending)
    return missing


def _started(run: FlowRun, at: datetime | None = None) -> LedgerEntry:
    return _entry(
        run,
        STARTED,
        LedgerStatus.PENDING,
        at=at,
        input=task_name(run),
        agent_output={"flow": run.flow_name, "run_id": run.run_id, "trigger": run.trigger},
    )


def _lifecycle(run: FlowRun, at: datetime | None = None) -> LedgerEntry | None:
    known = _LIFECYCLE.get(run.status)
    if known is None:
        return None
    action, status = known
    return _entry(run, action, status, at=at, output=run.error or f"{run.flow_name} {run.status}")


def _entry(run: FlowRun, action: str, status: LedgerStatus, *, at: datetime | None, **fields) -> LedgerEntry:
    if at is None:
        return LedgerEntry.new(LedgerSource.FLOW, task_id=task_of(run), action=action, status=status, **fields)
    return LedgerEntry(
        id=generate_id(),
        timestamp=at,
        source=LedgerSource.FLOW,
        task_id=task_of(run),
        action=action,
        status=status,
        **fields,
    )


def _parse(stamp: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(stamp) if stamp else None
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed is not None and parsed.tzinfo is None else parsed


def _earliest(created_at: str, first_row: datetime | None) -> datetime | None:
    """When the run began: its start time, or its task's first row if that is earlier or the start is unknown."""
    started = _parse(created_at)
    if first_row is not None and first_row.tzinfo is None:
        first_row = first_row.replace(tzinfo=UTC)
    candidates = [stamp for stamp in (started, first_row) if stamp is not None]
    return min(candidates) if candidates else None
