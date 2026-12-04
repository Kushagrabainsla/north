"""One message on the dashboard for each provider that cannot answer (issue #131).

The router says when a provider left a call with no answer, and when it answers again. The message
gives the provider's own sentence and what to do. It goes when the provider answers. However many
tasks, flow runs and approvals wait for the provider, there is one message.
"""

from __future__ import annotations

import logging

from approval.notices import NoticeStore
from config import secret_store

logger = logging.getLogger(__name__)

_WHY_CHARS = 400


def _key(provider: str) -> str:
    return f"provider:{provider}"


class ProviderMessages:
    """Writes and clears the message of each provider. It is the router's `ProviderWatch`."""

    def __init__(self, notices: NoticeStore) -> None:
        self._notices = notices
        # provider -> whether its message was written for the fault that lasts now. A provider that is not
        # here may have a message from before a restart.
        self._told: dict[str, bool] = {}

    def cannot_answer(self, provider: str, why: str) -> None:
        """*provider* left a call with no answer. Written once: a message you dismissed does not come back."""
        if self._told.get(provider):
            return
        self._told[provider] = True
        try:
            if self._notices.open_with(_key(provider)) is not None:
                return
            said = secret_store.store().hide(" ".join(why.split()))[:_WHY_CHARS]
            self._notices.add(
                title=f"{provider} cannot answer",
                message=(
                    f"The reason: {said}\n\n"
                    f"Work that needs {provider} waits, and north tries again by itself. Correct the fault, "
                    "for example the key or the credit of the account. Or choose a different model in "
                    "Settings > Models.\n\n"
                    "In Autonomous mode, an action that needs the approval model waits too. To answer the cards "
                    "yourself, set the approval mode to Ask or Safe."
                ),
                source="inference",
                key=_key(provider),
            )
        except Exception:  # a message that cannot be written must not fail the call
            logger.warning("Could not write the message for provider %s", provider, exc_info=True)

    def answers(self, provider: str) -> None:
        """*provider* answered, or it is not in use any more. Called for each answer, so it reads the store once."""
        if self._told.get(provider) is False:
            return
        self._told[provider] = False
        try:
            self._notices.clear(_key(provider))
        except Exception:
            logger.warning("Could not clear the message for provider %s", provider, exc_info=True)
