"""Model-availability failure classification for orchestration flows."""

from __future__ import annotations

from dataclasses import dataclass

MODEL_SCARCITY_MESSAGE = "model pool exhausted - retry when model access recovers"


@dataclass(frozen=True)
class AgentFailure:
    """Why north failed a task after every retry, and the kind of failure it was.

    *waits_for* is the missing resource that stopped it ("a model", "the network"), from
    `inference.exceptions.missing_resource`, or "" for a real failure. A task with one is
    queued to run again when the resource is back. *error_type* is a label for the ledger;
    it decides nothing.
    """

    reason: str
    error_type: str | None = None
    waits_for: str = ""
