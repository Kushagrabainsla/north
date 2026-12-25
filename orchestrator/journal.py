"""Recording what happened on a task.

Every notable moment in a task has two audiences: the ledger, which keeps it
durably for later reasoning, and the live event stream, which shows it to
whoever is watching right now. They are always written together, so they are
written by one collaborator rather than two lines repeated at every call site.

Anything that needs to report on a task takes a ``TaskJournal`` instead of a
ledger *and* a stream manager - one direct dependency instead of two
(docs/CODING_STYLE.md Section 4.11).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from ledger.base import LedgerWriter
from ledger.models import TASK_ENDINGS, LedgerEntry, LedgerSource, LedgerStatus
from ledger.status import LIFECYCLE_ACTIONS
from orchestrator.stream import EventStreamManager

logger = logging.getLogger(__name__)


class TaskJournal:
    """Writes a task's events to the ledger and the live stream."""

    def __init__(self, *, ledger: LedgerWriter, stream_manager: EventStreamManager) -> None:
        self._ledger = ledger
        self._stream_manager = stream_manager
        self._on_ended: list[Callable[[str], object]] = []
        # The start row of each quiet task (north's own upkeep), kept back until the task stops.
        self._held: dict[str, LedgerEntry] = {}

    def hold(self, start: LedgerEntry) -> None:
        """Keep a quiet task's start row back. It is written when the task stops, and dropped when it completes.

        North's own scheduled upkeep runs about 300 times a week. One that
        finishes is not work to list, so it leaves no task rows. One that stops
        asks you to resume or discard it, so from that stop on it is recorded
        like any task: its start row first, then every lifecycle row.
        """
        if start.task_id:
            self._held[start.task_id] = start

    def is_quiet(self, task_id: str) -> bool:
        return task_id in self._held

    async def _write_held(self, entry: LedgerEntry) -> bool:
        """Deal with a quiet task's held start row before *entry*; False when *entry* is not to be written."""
        held = self._held.get(entry.task_id or "")
        if held is None:
            return True
        if entry.action not in LIFECYCLE_ACTIONS:
            # A flow's note about a step belongs to the task's rows, and a quiet task has none yet.
            return entry.source is not LedgerSource.FLOW
        del self._held[held.task_id or ""]
        if entry.action == "task_completed" and not entry.error_type:
            return False
        await self._ledger.write(held)
        return True

    def when_ended(self, callback: Callable[[str], object]) -> None:
        """Call *callback* with a task's id once its ending row is in the ledger.

        Every ending the orchestrator writes - completed, failed, cancelled,
        stuck, needs attention - goes through `write`, so this is the one place
        that sees them all, and only after the row is stored.
        """
        self._on_ended.append(callback)

    async def emit(self, task_id: str, event: str, payload: dict[str, Any] | None = None) -> None:
        """Send a live event to whoever is watching this task."""
        await self._stream_manager.emit(task_id, event, payload or {})

    async def stream_note(self, task_id: str, note: str) -> None:
        """Append text to the streamed answer.

        Used for after-the-fact notes (unmet Definition of Done, unverified
        claims). The answer has already been streamed token-by-token by the time
        these run, so a note that is only attached to the result would never
        reach the reader live.
        """
        await self.emit(task_id, "token", {"text": note})

    async def write(self, entry: LedgerEntry) -> None:
        """Ledger write with error logging; safe to fire-and-forget."""
        try:
            if not await self._write_held(entry):
                return
            await self._ledger.write(entry)
        except Exception as exc:
            logger.error("Ledger write failed task=%s action=%s: %s", entry.task_id, entry.action, exc)
            return
        if entry.task_id and entry.source is LedgerSource.SYSTEM and entry.action in TASK_ENDINGS:
            for callback in self._on_ended:
                try:
                    callback(entry.task_id)
                except Exception:
                    logger.exception("A task-ended listener failed for task %s", entry.task_id)

    async def record(
        self,
        task_id: str,
        action: str,
        *,
        status: LedgerStatus = LedgerStatus.COMPLETED,
        source: LedgerSource = LedgerSource.SYSTEM,
        agent: str | None = None,
        input: str = "",
        output: str = "",
        agent_output: dict[str, Any] | None = None,
        tools_used: list[str] | None = None,
        error_type: str | None = None,
        event: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Record what happened: a durable ledger entry, then the live event.

        The keyword arguments mirror ``LedgerEntry``'s own fields, so this is the
        ledger write with the matching emit attached - the one thing a caller
        cannot forget to do. The defaults describe the common case: a completed
        system action.

        The event name defaults to the action, which is what makes a ledger
        history and a live stream tell the same story. Pass ``event`` only where
        the two genuinely differ.
        """
        await self.write(
            LedgerEntry.new(
                source=source,
                task_id=task_id,
                agent=agent,
                action=action,
                input=input,
                output=output,
                agent_output=agent_output,
                tools_used=tools_used or [],
                status=status,
                error_type=error_type,
            )
        )
        await self.emit(task_id, event or action, payload)
