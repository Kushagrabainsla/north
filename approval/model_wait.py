"""Requests that wait for the approval model (issue #131).

In Autonomous mode a model decides for you. When no model could answer (an account with no
credit, a provider that is down, no network), north took that for "cannot decide" and put the
card to you: 36 cards in 6 days while one account had no credit. That is not a question for
you. It is a fault to correct.

So the request waits here, as it would wait for you on a card: for as long as it takes, in
every caller, with nothing run twice. North asks the model again each minute, and one notice on
the dashboard says why work waits. The notice goes when no request waits. To answer the cards
yourself in the meantime, change the mode to Ask or Safe: a waiting request is ruled on again
under the mode of that moment (`ApprovalPolicy.rule`).
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, TypeVar

from config import secret_store
from inference.exceptions import missing_resource

if TYPE_CHECKING:
    from approval.notices import NoticeStore

logger = logging.getLogger(__name__)

# How long a request waits before north asks the model again. A provider's own shorter time wins.
RETRY_SECONDS = 60.0
NOTICE_KEY = "approval-model"
_ERROR_CHARS = 400

T = TypeVar("T")


class ModelWait:
    """The requests that wait for the approval model, and the one notice that says so."""

    def __init__(self, notices: NoticeStore | None = None, *, retry_seconds: float = RETRY_SECONDS) -> None:
        self._notices = notices
        self._retry_seconds = retry_seconds
        self._waiting: Counter[str] = Counter()
        # Whether the notice was written for the requests that wait now. Written once: a notice
        # that you dismissed must not come back each minute.
        self._told = False

    def tasks(self) -> frozenset[str]:
        """The tasks with a request that waits for the approval model now."""
        return frozenset(task for task in self._waiting if task)

    def forget_old_notice(self) -> None:
        """At start nothing waits, so a notice left from before a restart is not true any more."""
        self._clear_notice()

    async def until_answered(self, task_id: str | None, ask: Callable[[], Awaitable[T]]) -> T:
        """Give the result of *ask*. While it fails because no model could answer, wait and ask again.

        The task counts as waiting from the first failure until this returns, the time of each
        new try included. Any other error of *ask* is raised as it is.
        """
        task = task_id or ""
        waits = False
        try:
            while True:
                try:
                    return await ask()
                except Exception as exc:
                    if not (resource := missing_resource(exc)):
                        raise
                    if not waits:
                        waits = True
                        if not self._waiting:
                            logger.warning("The approval model cannot answer (%s is missing): requests wait", resource)
                        self._waiting[task] += 1
                    self._say_why(resource, exc)
                    await asyncio.sleep(self._seconds(exc))
        finally:
            if waits:
                self._waiting[task] -= 1
                if self._waiting[task] <= 0:
                    del self._waiting[task]
                if not self._waiting:
                    logger.info("No request waits for the approval model any more")
                    self._told = False
                    self._clear_notice()

    def _seconds(self, error: BaseException) -> float:
        retry_after = getattr(error, "retry_after", None)
        if isinstance(retry_after, (int, float)) and retry_after > 0:
            return min(max(float(retry_after), 1.0), self._retry_seconds)
        return self._retry_seconds

    def _say_why(self, resource: str, error: BaseException) -> None:
        """One notice on the dashboard for the fault, however many requests wait and however long."""
        if self._told or self._notices is None:
            return
        self._told = True
        try:
            if self._notices.open_with(NOTICE_KEY) is not None:
                return
            said = secret_store.store().hide(" ".join(str(error).split()))[:_ERROR_CHARS]
            self._notices.add(
                title="The approval model cannot answer",
                message=(
                    f"North has no answer from the approval model, because {resource} is missing: {said}\n\n"
                    "In Autonomous mode, each action that needs its decision waits, and north asks again "
                    "each minute. Nothing is lost. Correct the fault, or choose a different model for "
                    "approvals in Settings. To answer the cards yourself, set the approval mode to Ask or Safe."
                ),
                source="approval",
                key=NOTICE_KEY,
            )
        except Exception:  # a notice that cannot be written must not stop the wait
            logger.warning("Could not write the approval model's notice", exc_info=True)

    def _clear_notice(self) -> None:
        if self._notices is None:
            return
        try:
            self._notices.clear(NOTICE_KEY)
        except Exception:
            logger.warning("Could not clear the approval model's notice", exc_info=True)
