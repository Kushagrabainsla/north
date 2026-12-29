"""The status of a run, and the one function that reads it from ledger rows.

A run is one piece of work north does: a chat task, a flow run, a schedule's firing.
Its status was worked out in four places, and they disagreed: a running task read
"pending" in one and "running" in another, and a flow that waited for a model read
"paused" where a chat task in the same state read "queued" (issue #181, problem 5).
Every reader now uses `TaskStatus` and, when it has only ledger rows, `status_of`.
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum
from typing import Protocol

from ledger.models import TASK_ENDINGS


class TaskStatus(StrEnum):
    """Every state a run can be in. The first four can still go on; the rest are endings."""

    RUNNING = "running"
    # Running again after it waited for a model: the wait loop started it.
    RETRYING = "retrying"
    # No model, network or credit: it waits and starts again by itself (CODING_STYLE §13.5).
    QUEUED = "queued"
    # It needs you: you paused it, or it stopped on an error you can look at. It resumes where it stopped.
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    # You said no to a step that asked first.
    REJECTED = "rejected"
    NEEDS_ATTENTION = "needs_attention"
    # Rows written before a missing model put a task in the queue.
    SKIPPED = "skipped"

    @property
    def is_working(self) -> bool:
        """Something runs it right now."""
        return self in WORKING

    @property
    def is_stopped(self) -> bool:
        """Nothing runs it, and it can go on: it waits for a model, or for you."""
        return self in STOPPED

    @property
    def has_ended(self) -> bool:
        return self in ENDED


WORKING = frozenset({TaskStatus.RUNNING, TaskStatus.RETRYING})
STOPPED = frozenset({TaskStatus.QUEUED, TaskStatus.PAUSED})
LIVE = WORKING | STOPPED
ENDED = frozenset(TaskStatus) - LIVE

# A lifecycle row that is not an ending, and the status a run has once it is written.
_LIFECYCLE: dict[str, TaskStatus] = {
    "task_queued": TaskStatus.QUEUED,
    "task_retrying": TaskStatus.RETRYING,
    "task_paused": TaskStatus.PAUSED,
    # Running again: the pause or the wait before it no longer holds.
    "task_resumed": TaskStatus.RUNNING,
}
# Every action that says where a run is. A run's status is its latest one of these.
LIFECYCLE_ACTIONS = frozenset(_LIFECYCLE) | frozenset(TASK_ENDINGS)


class _Row(Protocol):
    @property
    def action(self) -> str | None: ...


def status_of(rows: Iterable[_Row]) -> TaskStatus:
    """The status of the run whose ledger *rows* these are, newest first.

    It is the latest lifecycle row, never the latest row: each step is logged
    as completed, so the latest row made a running task read as done. A run
    with no lifecycle row yet is running.
    """
    for row in rows:
        action = row.action or ""
        if action in TASK_ENDINGS:
            return TaskStatus(TASK_ENDINGS[action])
        if action in _LIFECYCLE:
            return _LIFECYCLE[action]
    return TaskStatus.RUNNING
