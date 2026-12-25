"""Flow runs, as the flow code reads and writes them.

A flow run is one row of the one run record (`ledger.RunStore`), the same table
a chat task's run is in. `FlowRunStore` is the flow's view of it: the flow's
names for the columns, and only flow runs. It holds no SQL and no status rule.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ledger import FLOW, Run, RunStore, TaskStatus, owns_task

# Told each time a run starts or changes status: the run after the change, and its status before ("" for a new run).
RunChanged = Callable[["FlowRun", str], None]

# A run that can go on, and is not running: it waits for a model, or for you.
STOPPED = frozenset({TaskStatus.QUEUED.value, TaskStatus.PAUSED.value})
# A run something works on now.
WORKING = frozenset({TaskStatus.RUNNING.value, TaskStatus.RETRYING.value})
_ENDINGS = ("completed", "failed", "rejected", "cancelled")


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
    # Whether a step of it began to change something (the one has-acted flag, CODING_STYLE §13.5).
    has_acted: bool = False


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
    return owns_task(run_id=run.run_id, task_id=run.task_id, trigger=run.trigger)


class FlowRunStore:
    """The flow runs in the run record.

    The store contains only structured step outputs and never executes code.
    Callers decide which values are safe for their flow to persist.

    Given a path, it opens a record of its own there (and takes in the rows of
    an older `flow_runs` table in that file). North gives it the one `RunStore`.

    *on_change* is told each time a flow run starts or its status changes.
    """

    def __init__(self, runs: RunStore | Path, on_change: RunChanged | None = None) -> None:
        if not isinstance(runs, RunStore):
            path = Path(runs)
            runs = RunStore(path)
            runs.import_legacy(flow_runs=path)
        self._runs = runs
        if on_change is not None:
            runs.when_changed(lambda run, before: on_change(_flow_run(run), before) if run.kind == FLOW else None)

    @property
    def runs(self) -> RunStore:
        """The run record this is a view of."""
        return self._runs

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
        """Record a new run as running, before any of its steps starts."""
        if self._runs.get(run_id) is not None:
            raise ValueError(f"Run '{run_id}' is already recorded")
        return _flow_run(
            self._runs.open(
                run_id=run_id,
                kind=FLOW,
                task_id=task_id,
                definition=flow_name,
                fingerprint=flow_fingerprint,
                trigger=trigger,
                test_mode=test_mode,
                owns_task=owns_task(run_id=run_id, task_id=task_id, trigger=trigger),
                agent=agent,
                input=inputs or {},
            )
        )

    def get(self, run_id: str) -> FlowRun | None:
        run = self._runs.get(run_id)
        return _flow_run(run) if run is not None and run.kind == FLOW else None

    def list_runs(self, flow_name: str | None = None, limit: int | None = 50) -> list[FlowRun]:
        """Most recently started runs first, optionally for one flow; every one when *limit* is None.

        Ordered by start time, falling back to the last update for runs that
        predate the start time being recorded.
        """
        return [_flow_run(run) for run in self._runs.list_runs(kind=FLOW, definition=flow_name, limit=limit)]

    def stopped_before(self, before: datetime) -> list[FlowRun]:
        """Scheduled runs paused or queued, last touched before *before*."""
        return [
            run
            for run in (_flow_run(row) for row in self._runs.list_runs(kind=FLOW, statuses=STOPPED))
            if run.trigger == "schedule" and not run.test_mode and run.updated_at < before.isoformat()
        ]

    def flow_of(self, task_id: str) -> str:
        """The flow a step's task id runs for, or "" when it is not a flow step.

        A step runs as its run's task, or as `flow:<run id>` when the run has none (flow_runner.py).
        """
        if task_id.startswith("flow:"):
            run = self.get(task_id.removeprefix("flow:"))
            return run.flow_name if run is not None else ""
        return self.flow_names_for_tasks([task_id]).get(task_id, "") if task_id else ""

    def ending_of(self, task_id: str) -> str | None:
        """How the run that a step's task id belongs to ended, or None: a paused or queued run can still go on."""
        run = self.get(task_id.removeprefix("flow:")) if task_id.startswith("flow:") else self.latest_for_task(task_id)
        ended = run is not None and run.status in _ENDINGS
        return run.status if run is not None and ended else None

    def flow_names_for_tasks(self, task_ids: list[str]) -> dict[str, str]:
        """The flow each of *task_ids* ran for, where one did."""
        return self._runs.definitions_for_tasks(FLOW, task_ids)

    def prune(self, before: datetime) -> int:
        """Delete finished runs last touched before *before*; returns how many.

        A run that is still running, paused or queued is never pruned - it can
        be resumed, so its checkpoint is the only copy of its progress. The record
        of a chat task that ended that long ago goes with them.
        """
        return self._runs.prune(before)

    def remove_flow(self, flow_name: str) -> int:
        """Delete every run of *flow_name*, a flow that is gone; returns how many.

        None of them can resume without their flow, and a new flow given the
        same name would otherwise show them as its own history.
        """
        return self._runs.remove_definition(FLOW, flow_name)

    def pause_interrupted(self) -> int:
        """Pause runs still recorded as running, at the step they were on; returns how many.

        Run at startup: nothing can be running before the process that would
        run it exists, so a "running" run was cut off by the last shutdown -
        perhaps while a step waited on a card, which does not survive a restart.
        It pauses like any other interrupted step (CODING_STYLE §13.5), so it can
        be resumed there rather than read as failed or as in progress forever.
        """
        running = self._runs.list_runs(kind=FLOW, statuses=WORKING)
        for run in running:
            self._runs.set_status(
                run.run_id, "paused", reason="North stopped during this step. Resume to run it again."
            )
        return len(running)

    def latest_for_task(self, task_id: str) -> FlowRun | None:
        """The latest run started for *task_id*, the id a card about the run carries."""
        if not task_id:
            return None
        for run in self._runs.list_for_task(task_id, live_only=False):
            if run.kind == FLOW and run.task_id == task_id:
                return _flow_run(run)
        return None

    def discard(self, run_id: str, *, reason: str = "Discarded while paused") -> FlowRun:
        """End a paused or queued run without finishing it, saying why. Its finished steps' outputs stay on record."""
        run = self.get(run_id)
        if run is None:
            raise KeyError(f"Unknown flow run: {run_id}")
        if run.status not in STOPPED:
            raise ValueError(f"Only a paused or waiting run can be discarded; this one is {run.status}.")
        return self.update(
            run_id,
            status="cancelled",
            current_step=run.current_step,
            outputs=run.outputs,
            error=f"{reason}: {run.error}" if run.error else f"{reason}.",
        )

    def checkpoint(self, run_id: str, *, current_step: int, outputs: list[dict[str, Any]]) -> FlowRun:
        """Record where a run is: the step it is on, and what the steps before it gave. Its status stays."""
        run = self._runs.checkpoint(run_id, step=current_step, outputs=outputs)
        if run is None:
            raise KeyError(f"Unknown flow run: {run_id}")
        return _flow_run(run)

    def update(
        self,
        run_id: str,
        *,
        status: str,
        current_step: int,
        outputs: list[dict[str, Any]],
        error: str = "",
    ) -> FlowRun:
        run = self._runs.set_status(run_id, status, step=current_step, outputs=outputs, reason=error)
        if run is None:
            raise KeyError(f"Unknown flow run: {run_id}")
        return _flow_run(run)


def _flow_run(run: Run) -> FlowRun:
    return FlowRun(
        run_id=run.run_id,
        flow_name=run.definition,
        task_id=run.task_id,
        agent=run.agent,
        status=run.status,
        current_step=run.step,
        inputs=run.input,
        outputs=run.outputs,
        flow_fingerprint=run.fingerprint,
        test_mode=run.test_mode,
        error=run.reason,
        updated_at=run.updated_at,
        created_at=run.created_at,
        trigger=run.trigger,
        has_acted=run.has_acted,
    )
