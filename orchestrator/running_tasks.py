"""Chat tasks in flight, as the orchestrator reads and writes them.

A chat task is one row of the one run record (`ledger.RunStore`), the same table
a flow run is in. `RunningTaskStore` is the task's view of it: a `TaskRequest`
for the row's input, and async methods. It holds no SQL.

A task's row is written when the task starts (submit or resume), heartbeated as
it makes progress, and ended when the task ends. Only a run that can still go
on (running, retrying, queued, paused) is "in flight": `get`, `list_all` and
`list_queued` return those. Rows that are in flight at a start were cut off -
the reconciliation sweep resumes or pauses them, and the watchdog stops tasks
whose heartbeat has gone stale.

The row keeps the full request (prompt, source, workspace, context), so a
resumed task rebuilds its exact ``TaskRequest`` - something the ledger, which
only stores the prompt, could not do.

A flow run that is a task of its own is in flight the same way. Its
`RunningTask` has `kind` "flow" and the flow's name, and a request that only names it.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ledger import CHAT, Run, RunStore, TaskStatus
from ledger.models import LedgerSource
from ledger.status import LIVE
from orchestrator.models import TaskRequest

logger = logging.getLogger(__name__)

_LIVE = [status.value for status in LIVE]
_WORKING = [TaskStatus.RUNNING.value, TaskStatus.RETRYING.value]


@dataclass(frozen=True)
class RunningTask:
    """One interrupted-or-active task from the run record."""

    task_id: str
    request: TaskRequest
    attempt: int
    started_at: datetime
    heartbeat_at: datetime
    has_side_effects: bool = False
    status: str = "running"  # "running" | "paused" | "queued" | "retrying"
    domain: str = "general"
    description: str = ""
    # "chat", or "flow" for a flow run that is a task of its own.
    kind: str = CHAT
    run_id: str = ""
    # The flow a flow run runs. Empty for a chat task.
    definition: str = ""


class RunningTaskStore:
    """The tasks in flight in the run record. All methods are async (off-loop I/O)."""

    def __init__(self, runs: RunStore | Path) -> None:
        if not isinstance(runs, RunStore):
            path = Path(runs)
            runs = RunStore(path)
            runs.import_legacy(running_tasks=path)
        self._runs = runs

    @property
    def runs(self) -> RunStore:
        """The run record this is a view of."""
        return self._runs

    async def mark_running(
        self, task_id: str, request: TaskRequest, *, attempt: int = 0, domain: str = "general"
    ) -> None:
        """Record (or refresh) a chat task as in-flight. ``started_at`` is set once."""
        await asyncio.to_thread(
            self._runs.open,
            run_id=task_id,
            kind=CHAT,
            task_id=task_id,
            trigger=request.source.value,
            input={
                "prompt": request.prompt,
                "source": request.source.value,
                "workspace": request.workspace,
                "context": request.context,
            },
            attempt=attempt,
            domain=domain,
        )

    async def heartbeat(self, task_id: str) -> None:
        """Advance a task's heartbeat to now. No-op if the task is not registered."""
        await asyncio.to_thread(self._runs.heartbeat, task_id)

    async def mark_side_effect(self, task_id: str) -> None:
        """Flag that this task performed a mutating action (so it is not blindly re-run)."""
        await asyncio.to_thread(self._runs.mark_acted, task_id)

    async def _move(self, task_id: str, status: TaskStatus, expect: list[str], **fields) -> bool:
        def move() -> bool:
            run = self._runs.task_run(task_id)
            return run is not None and (
                self._runs.set_status(run.run_id, status.value, expect=expect, **fields) is not None
            )

        return await asyncio.to_thread(move)

    async def mark_paused(self, task_id: str, reason: str = "", *, stopped_too: bool = False) -> bool:
        """Pause an initial run or an active recovery attempt; with *stopped_too*, one that is queued as well."""
        return await self._move(task_id, TaskStatus.PAUSED, _LIVE if stopped_too else _WORKING, reason=reason)

    async def count_resume(self, task_id: str) -> None:
        """Count one more attempt to run a cut-off task again, so one that keeps stopping north is not run forever."""

        def count() -> None:
            run = self._runs.task_run(task_id)
            if run is not None:
                self._runs.set_status(run.run_id, run.status, attempt=run.attempt + 1)

        await asyncio.to_thread(count)

    async def end_what_it_started(self, task_id: str, reason: str) -> int:
        """Cancel the runs still working under *task_id*, such as a flow's test run; returns how many."""
        ended = await asyncio.to_thread(
            lambda: self._runs.end_for_task(task_id, TaskStatus.CANCELLED.value, reason, only_working=True)
        )
        return len(ended)

    async def pause_cut_off_steps(self, reason: str) -> int:
        """Pause runs that are a step of another task and were working when north stopped; returns how many.

        Their task is resumed or paused by the restart rule. The run itself can be resumed where it stopped.
        """

        def pause() -> int:
            cut_off = [run for run in self._runs.list_runs(statuses=_WORKING) if not run.owns_task]
            for run in cut_off:
                self._runs.set_status(run.run_id, TaskStatus.PAUSED.value, reason=reason)
            return len(cut_off)

        return await asyncio.to_thread(pause)

    async def mark_running_from_paused(self, task_id: str) -> bool:
        """Transition a paused task back to running. Returns True if found and paused."""
        return await self._move(task_id, TaskStatus.RUNNING, [TaskStatus.PAUSED.value], reason="")

    async def mark_queued(self, task_id: str, *, attempt: int = 0, reason: str = "") -> bool:
        """Mark a task as queued waiting for model availability/capacity."""
        return await self._move(task_id, TaskStatus.QUEUED, _LIVE, attempt=attempt, reason=reason)

    async def mark_retrying_from_queued(self, task_id: str) -> bool:
        """Claim a queued task and expose that its recovery attempt is running."""
        return await self._move(task_id, TaskStatus.RETRYING, [TaskStatus.QUEUED.value])

    async def end(
        self, task_id: str, status: str, *, reason: str = "", result: str = "", cost_usd: float | None = None
    ) -> bool:
        """Record how a task ended. Its row stays, with when it ended and what it cost."""
        return await self._move(task_id, TaskStatus(status), _LIVE, reason=reason, result=result, cost_usd=cost_usd)

    async def list_queued(self) -> list[RunningTask]:
        """Return all queued tasks waiting for execution, oldest first."""
        return await self._list([TaskStatus.QUEUED.value])

    async def get(self, task_id: str) -> RunningTask | None:
        """The task *task_id* while it is in flight."""
        run = await asyncio.to_thread(self._runs.task_run, task_id)
        return _task(run) if run is not None else None

    async def clear(self, task_id: str) -> None:
        """Take a task out of flight when nothing recorded how it ended. Its row stays, as cancelled."""
        await self._move(task_id, TaskStatus.CANCELLED, _LIVE)

    async def list_active(self, exclude_task_id: str | None = None) -> list[dict]:
        """Return dicts of currently running tasks, newest first, for agent awareness.

        Each dict contains: task_id, domain, description, started_at, heartbeat_at,
        and status. Pass exclude_task_id to omit the caller's own task.
        """
        running = await self._list([TaskStatus.RUNNING.value])
        return [
            {
                "task_id": task.task_id,
                "domain": task.domain,
                "description": task.description,
                "started_at": task.started_at.isoformat(),
                "heartbeat_at": task.heartbeat_at.isoformat(),
                "status": task.status,
            }
            for task in reversed(running)
            if not (exclude_task_id and task.task_id == exclude_task_id)
        ]

    async def list_all(self) -> list[RunningTask]:
        """Return every task in flight, oldest first."""
        return await self._list(_LIVE)

    async def _list(self, statuses: list[str]) -> list[RunningTask]:
        runs = await asyncio.to_thread(
            lambda: self._runs.list_runs(statuses=statuses, owning_only=True, oldest_first=True)
        )
        return [_task(run) for run in runs]


def _task(run: Run) -> RunningTask:
    """*run* as a task in flight. A flow run's request names the flow; its inputs stay in the record."""
    if run.kind == CHAT:
        try:
            source = LedgerSource(run.input.get("source", ""))
        except ValueError:
            logger.warning("runs: unknown source %r for task %s; using prompt", run.input.get("source"), run.run_id)
            source = LedgerSource.PROMPT
        request = TaskRequest(
            prompt=run.input.get("prompt", ""),
            source=source,
            workspace=run.input.get("workspace") or "",
            context=run.input.get("context") or "",
        )
    else:
        request = TaskRequest(prompt=run.definition or run.kind, source=LedgerSource.FLOW)
    started = run.created_at or run.updated_at
    return RunningTask(
        task_id=run.work_task_id,
        request=request,
        attempt=run.attempt,
        started_at=datetime.fromisoformat(started),
        heartbeat_at=datetime.fromisoformat(run.heartbeat_at or started),
        has_side_effects=run.has_acted,
        status=run.status,
        domain=run.domain,
        description=run.description,
        kind=run.kind,
        run_id=run.run_id,
        definition=run.definition,
    )
