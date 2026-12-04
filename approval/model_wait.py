"""Requests that wait for the approval model (issue #131).

In Autonomous mode a model decides for you. When no model could answer (an account with no
credit, a provider that is down, no network), north took that for "cannot decide" and put the
card to you: 36 cards in 6 days while one account had no credit. That is not a question for
you. It is a fault to correct.

So the request waits here, as it would wait for you on a card: for as long as it takes, in
every caller, with nothing run twice. North asks the model again each minute. The message of the
provider on the dashboard says why (`orchestrator/provider_messages.py`). To answer the cards
yourself in the meantime, change the mode to Ask or Safe: a waiting request is ruled on again
under the mode of that moment (`ApprovalPolicy.rule`).
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from typing import TypeVar

from inference.exceptions import missing_resource

logger = logging.getLogger(__name__)

# How long a request waits before north asks the model again. A provider's own shorter time wins.
RETRY_SECONDS = 60.0

T = TypeVar("T")


class ModelWait:
    """The requests that wait for the approval model."""

    def __init__(self, *, retry_seconds: float = RETRY_SECONDS) -> None:
        self._retry_seconds = retry_seconds
        self._waiting: Counter[str] = Counter()

    def tasks(self) -> frozenset[str]:
        """The tasks with a request that waits for the approval model now."""
        return frozenset(task for task in self._waiting if task)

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
                    await asyncio.sleep(self._seconds(exc))
        finally:
            if waits:
                self._waiting[task] -= 1
                if self._waiting[task] <= 0:
                    del self._waiting[task]
                if not self._waiting:
                    logger.info("No request waits for the approval model any more")

    def _seconds(self, error: BaseException) -> float:
        retry_after = getattr(error, "retry_after", None)
        if isinstance(retry_after, (int, float)) and retry_after > 0:
            return min(max(float(retry_after), 1.0), self._retry_seconds)
        return self._retry_seconds
