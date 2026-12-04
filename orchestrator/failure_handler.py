"""Failure Handler (Stage 4).

See docs/CODING_STYLE.md Sections 5.2, 6.7, 10.3, 11, 13, 14.1.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from inference.exceptions import A_MODEL, RequestRejectedError, missing_resource

if TYPE_CHECKING:
    from orchestrator.stream import EventStreamManager

logger = logging.getLogger(__name__)

# Error types where a retry cannot succeed: the failure is deterministic
# (missing prompt file, bad pool name, a request the provider rejects), so
# retrying just burns time and cost.
_NON_RETRYABLE_ERROR_TYPES = frozenset({"config_error", "bad_request"})


def classify_error(exc: Exception) -> str:
    """Return a stable error-type tag for a failed agent exception.

    Tags are used in LedgerEntry.error_type and the agent_failed SSE event so
    operators can filter and alert on specific failure categories without parsing
    free-form error strings.

    A tag is a label for the ledger. It decides nothing: whether work waits or
    fails is `inference.exceptions.missing_resource`, in every caller (issue #131).

    Categories (mutually exclusive, checked in priority order):
      model_unavailable - no model could answer (`missing_resource` says "a model")
      bad_request     - the provider rejected this request and answers others
      rate_limit      - provider returned HTTP 429 or equivalent
      context_overflow - model context window exceeded
      timeout         - network or asyncio timeout
      network         - connection-level failure
      parse_error     - agent returned malformed / non-JSON output
      config_error    - misconfigured agent (missing prompt, bad pool name)
      logic_error     - everything else (programming error, assertion, etc.)
    """
    # A missing model first, by the one rule. It walks the cause chain, so an error
    # wrapped in OrchestratorError and the like is still recognised.
    if missing_resource(exc) == A_MODEL:
        return "model_unavailable"
    if isinstance(exc, RequestRejectedError):
        return "bad_request"

    msg = str(exc).lower()
    name = type(exc).__name__

    if "429" in msg or "rate limit" in msg or "ratelimit" in msg or "rate_limit" in name.lower():
        return "rate_limit"
    if "context" in msg and ("length" in msg or "window" in msg or "exceed" in msg):
        return "context_overflow"
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or "timeout" in msg:
        return "timeout"
    # Deterministic filesystem failures (missing prompt file, permission denied)
    # are config errors, not network: a retry cannot create the file or grant
    # access, so they must stay out of the retryable network bucket.
    if isinstance(exc, (FileNotFoundError, PermissionError, IsADirectoryError, NotADirectoryError)):
        return "config_error"
    # Connection-level failures only. Matched as ConnectionError rather than the
    # whole OSError family, which also covers the filesystem errors handled above.
    if isinstance(exc, ConnectionError) or any(
        kw in msg for kw in ("connection", "network", "unreachable", "refused", "socket")
    ):
        return "network"
    if "agentoutputparseerror" in name.lower() or "parse" in name.lower() or "json" in msg:
        return "parse_error"
    if "agentconfigerror" in name.lower() or "config" in name.lower():
        return "config_error"
    return "logic_error"


class FailureHandler:
    """Manages agent retries and back-off cooldowns."""

    def __init__(
        self,
        stream_manager: EventStreamManager | None = None,
        max_retries: int = 3,
        base_cooldown_seconds: float = 2.0,
    ) -> None:
        self._stream_manager = stream_manager
        self.max_retries = max_retries
        self.base_cooldown_seconds = base_cooldown_seconds
        # Maps (task_id, agent_name) -> retry attempt count (1-indexed)
        self._retry_counts: dict[tuple[str, str], int] = {}

    def increment_retry_count(self, task_id: str, agent_name: str) -> int:
        """Increments and returns the new retry count."""
        key = (task_id, agent_name)
        self._retry_counts[key] = self._retry_counts.get(key, 0) + 1
        return self._retry_counts[key]

    def clear_retry_count(self, task_id: str, agent_name: str) -> None:
        """Remove the retry counter for a completed agent to prevent memory leaks."""
        self._retry_counts.pop((task_id, agent_name), None)

    def clear_all(self, task_id: str) -> None:
        """Remove all retry counters for a task once it completes."""
        keys = [k for k in self._retry_counts if k[0] == task_id]
        for k in keys:
            self._retry_counts.pop(k, None)

    async def handle_failure(self, task_id: str, agent_name: str, exception: Exception) -> bool:
        """Processes an agent failure.

        Decides if a retry is allowed, and waits out the cooldown before it.

        Returns:
            True if a retry should be attempted, False otherwise.
        """
        # Increment first so the count reflects attempts already made (1-indexed).
        # Note: max_retries bounds total *attempts* - max_retries=3 means the
        # agent runs at most 3 times (the first run plus 2 retries).
        attempt = self.increment_retry_count(task_id, agent_name)

        error_type = classify_error(exception)
        # A missing model or network is not tried again here. The task waits in the queue for it,
        # and its run continues where it stopped: a new attempt would start from the first step.
        resource = missing_resource(exception)
        retryable = not resource and error_type not in _NON_RETRYABLE_ERROR_TYPES

        # Emit failure event
        if self._stream_manager:
            await self._stream_manager.emit(
                task_id=task_id,
                event="agent_failed",
                data={
                    "agent": agent_name,
                    "error": str(exception),
                    "error_type": error_type,
                    "retry_attempt": attempt,
                    "max_retries": self.max_retries,
                    "will_retry": retryable and attempt < self.max_retries,
                },
            )

        if resource:
            logger.warning(
                "Agent '%s' stopped in task '%s' - %s is missing, so the task waits: %s",
                agent_name,
                task_id,
                resource,
                exception,
            )
            self.clear_retry_count(task_id, agent_name)
            return False

        if not retryable:
            logger.error(
                "Agent '%s' failed in task '%s' - error_type=%s is not retryable: %s",
                agent_name,
                task_id,
                error_type,
                exception,
                exc_info=True,
            )
            self.clear_retry_count(task_id, agent_name)
            return False

        if attempt >= self.max_retries:
            logger.error(
                "Agent '%s' failed in task '%s' - error_type=%s, retries exhausted (%d/%d): %s",
                agent_name,
                task_id,
                error_type,
                attempt,
                self.max_retries,
                exception,
                exc_info=True,
            )
            self.clear_retry_count(task_id, agent_name)
            return False

        # Calculate exponential back-off cooldown
        cooldown = self.base_cooldown_seconds * (2 ** (attempt - 1))
        logger.warning(
            "Agent '%s' failed in task '%s' - error_type=%s, attempt %d/%d, retrying in %.2fs: %s",
            agent_name,
            task_id,
            error_type,
            attempt,
            self.max_retries,
            cooldown,
            exception,
        )

        if self._stream_manager:
            await self._stream_manager.emit(
                task_id=task_id,
                event="agent_cooldown",
                data={
                    "agent": agent_name,
                    "cooldown_seconds": cooldown,
                },
            )

        await asyncio.sleep(cooldown)
        return True
