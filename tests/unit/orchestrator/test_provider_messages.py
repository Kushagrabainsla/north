"""Issue #131: one message on the dashboard for each provider that cannot answer. It goes when the provider answers."""

from __future__ import annotations

import pytest

from approval.notices import NoticeStore
from inference.cooldowns import CooldownStore
from inference.decisions import DecisionLog
from inference.dispatcher import ModelDispatcher
from inference.exceptions import AllModelsRateLimitedError, ModelDegenerateError, PoolRefreshError, RequestRejectedError
from inference.facts.catalog import FactsCatalog
from inference.facts.models import Endpoint, ModelFacts
from inference.facts.store import ModelFactsStore
from inference.provider_health import ProviderHealthTracker
from inference.routing.availability import AvailabilityView, EntitlementLedger
from inference.routing.chain import Requirements
from inference.routing.router import ChainRouter
from orchestrator.provider_messages import ProviderMessages

NO_CREDIT = RequestRejectedError(
    "acme returned 400 for big: Error code: 400 - {...}",
    status_code=400,
    body={"type": "error", "error": {"message": "Your credit balance is too low."}},
)


class Provider:
    def __init__(self, outcome: object) -> None:
        self.outcome = outcome

    async def complete(self, model_id: str, request=None) -> object:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _router(tmp_path, provider: Provider, notices: NoticeStore) -> ChainRouter:
    catalog = FactsCatalog(ModelFactsStore(tmp_path / "models.db"))
    catalog._publish(
        {"big": ModelFacts("big")},
        [Endpoint("big", "acme", "big", 1e-6, 1e-6), Endpoint("big", "removed", "big", 2e-6, 1e-6)],
    )
    availability = AvailabilityView(CooldownStore(), ProviderHealthTracker(), EntitlementLedger())
    router = ChainRouter(catalog, DecisionLog(tmp_path / "models.db"), availability, {"acme": provider}.get)
    router.set_provider_watch(ProviderMessages(notices))
    return router


async def _ask(router: ChainRouter) -> object:
    router._availability._cooldowns._expiry.clear()  # a later call, after the short cooldown
    return await router.dispatch(
        component="coder:compact", requirements=Requirements(), call_fn=lambda provider, model: provider.complete(model)
    )


@pytest.fixture(autouse=True)
def _no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("inference.routing.router._MAX_INLINE_WAIT_SECONDS", 0.0)
    monkeypatch.setattr("inference.routing.router._EMPTY_REPLY_PAUSE_SECONDS", 0.0)


async def test_many_calls_with_no_answer_give_one_message_in_the_providers_words(tmp_path) -> None:
    notices, provider = NoticeStore(), Provider(NO_CREDIT)
    router = _router(tmp_path, provider, notices)

    for _ in range(3):
        with pytest.raises(AllModelsRateLimitedError):
            await _ask(router)

    (message,) = notices.waiting()
    assert message.title == "acme cannot answer"
    assert "The reason: Your credit balance is too low." in message.message
    assert "Error code" not in message.message

    provider.outcome = "answer"
    assert await _ask(router) == "answer"
    assert notices.waiting() == [], "the provider works again"


async def test_a_provider_that_replies_with_nothing_useful_is_not_reported(tmp_path) -> None:
    notices = NoticeStore()
    router = _router(tmp_path, Provider(ModelDegenerateError("big", "acme")), notices)

    with pytest.raises(AllModelsRateLimitedError):
        await _ask(router)

    assert notices.waiting() == []


def test_a_message_you_dismissed_does_not_come_back_for_the_same_fault() -> None:
    notices = NoticeStore()
    messages = ProviderMessages(notices)
    messages.cannot_answer("acme", "no credit")
    notices.dismiss(notices.waiting()[0].id)

    messages.cannot_answer("acme", "no credit")
    assert notices.waiting() == []

    messages.answers("acme")
    messages.cannot_answer("acme", "no credit again")
    assert len(notices.waiting()) == 1, "a new fault is a new message"


def test_a_message_from_before_a_restart_goes_when_the_provider_answers() -> None:
    notices = NoticeStore()
    ProviderMessages(notices).cannot_answer("acme", "no credit")

    after_restart = ProviderMessages(notices)
    after_restart.cannot_answer("acme", "no credit")
    assert len(notices.waiting()) == 1

    ProviderMessages(notices).answers("acme")
    assert notices.waiting() == []


def test_a_store_that_fails_does_not_fail_the_call() -> None:
    class Broken(NoticeStore):
        def open_with(self, key: str):
            raise OSError("disk full")

    messages = ProviderMessages(Broken())

    messages.cannot_answer("acme", "no credit")
    messages.answers("acme")


class Refreshing:
    """A provider whose catalog refresh fails or works."""

    name = "acme"

    def __init__(self) -> None:
        self.error: Exception | None = None

    def get_models(self) -> dict:
        return {}

    async def refresh(self) -> None:
        if self.error is not None:
            raise self.error


async def test_a_refused_key_is_the_same_one_message() -> None:
    notices, provider = NoticeStore(), Refreshing()
    dispatcher = ModelDispatcher([provider])
    dispatcher.set_provider_watch(ProviderMessages(notices))

    provider.error = PoolRefreshError("models.list() returned 401")
    await dispatcher.refresh_catalog()
    await dispatcher.refresh_catalog()
    (message,) = notices.waiting()
    assert message.title == "acme cannot answer" and "Check its key in Settings" in message.message

    provider.error = None
    await dispatcher.refresh_catalog()
    assert notices.waiting() == []


async def test_a_refresh_that_the_network_stopped_says_nothing_about_the_provider() -> None:
    notices, provider = NoticeStore(), Refreshing()
    dispatcher = ModelDispatcher([provider])
    messages = ProviderMessages(notices)
    dispatcher.set_provider_watch(messages)
    provider.error = PoolRefreshError("request failed: no route to host")

    await dispatcher.refresh_catalog()
    assert notices.waiting() == []

    messages.cannot_answer("acme", "no credit")
    provider.error = None
    await dispatcher.refresh_catalog()
    assert len(notices.waiting()) == 1, "a model list that loads does not prove that the account has credit"


def test_a_removed_provider_takes_its_message_with_it() -> None:
    notices = NoticeStore()
    dispatcher = ModelDispatcher([Refreshing()])
    messages = ProviderMessages(notices)
    dispatcher.set_provider_watch(messages)
    messages.cannot_answer("acme", "no credit")

    ModelDispatcher([]).take_over(dispatcher)

    assert notices.waiting() == []
