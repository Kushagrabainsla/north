"""`ChainRouter.check`: does a provider answer now, and if not, is it yours to correct?"""

from __future__ import annotations

import pytest

from inference.cooldowns import CooldownStore
from inference.decisions import DecisionLog
from inference.dispatcher import ModelDispatcher
from inference.exceptions import (
    ModelDegenerateError,
    ModelNotFoundError,
    ModelRateLimitedError,
    PaymentRequiredError,
    ProviderAuthError,
    ProviderUnavailableError,
    RequestRejectedError,
)
from inference.facts.catalog import FactsCatalog
from inference.facts.models import Endpoint, ModelFacts
from inference.facts.store import ModelFactsStore
from inference.provider_health import ProviderHealthTracker
from inference.routing.availability import AvailabilityView, EntitlementLedger
from inference.routing.router import ChainRouter

NO_CREDIT = RequestRejectedError(
    "acme returned 400", status_code=400, body={"error": {"message": "Your credit balance is too low."}}
)


class Watch:
    def __init__(self) -> None:
        self.told: dict[str, str] = {}

    def cannot_answer(self, provider: str, why: str) -> None:
        self.told[provider] = why

    def answers(self, provider: str) -> None:
        self.told.pop(provider, None)


class Provider:
    name = "acme"

    def __init__(self, **outcomes: object) -> None:
        self.outcomes = outcomes
        self.asked: list[str] = []

    def get_models(self) -> dict:
        return {}

    async def complete(self, model_id: str, _request) -> object:
        self.asked.append(model_id)
        outcome = self.outcomes.get(model_id, self.outcomes.get("default", "OK"))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _router(tmp_path, provider: Provider, models: int = 2, *, free: tuple[str, ...] = ()) -> tuple[ChainRouter, Watch]:
    names = [f"m{i}" for i in range(models)]
    catalog = FactsCatalog(ModelFactsStore(tmp_path / "models.db"))
    catalog._publish(
        {name: ModelFacts(name) for name in names},
        [Endpoint(name, "acme", name, 0.0 if name in free else 1e-6, 0.0 if name in free else 1e-6) for name in names]
        + [Endpoint("m0", "other", "m0", 1e-6, 1e-6)],
    )
    router = ChainRouter(
        catalog,
        DecisionLog(tmp_path / "models.db"),
        AvailabilityView(CooldownStore(), ProviderHealthTracker(), EntitlementLedger()),
        {"acme": provider}.get,
    )
    watch = Watch()
    router.set_provider_watch(watch)
    return router, watch


async def test_a_provider_that_answers_takes_one_question_and_ends_its_message(tmp_path) -> None:
    provider = Provider()
    router, watch = _router(tmp_path, provider)
    watch.told["acme"] = "no credit yesterday"

    assert await router.check("acme") == ""
    assert len(provider.asked) == 1
    assert watch.told == {}


async def test_no_credit_is_told_in_the_providers_words_after_a_few_questions(tmp_path) -> None:
    provider = Provider(default=NO_CREDIT)
    router, watch = _router(tmp_path, provider, models=30)

    assert await router.check("acme") == "Your credit balance is too low."
    assert watch.told == {"acme": "Your credit balance is too low."}
    assert len(provider.asked) <= 4


async def test_a_refused_key_is_yours_to_correct(tmp_path) -> None:
    router, watch = _router(tmp_path, Provider(default=ProviderAuthError("the key is wrong")))

    assert await router.check("acme")
    assert "acme" in watch.told


@pytest.mark.parametrize(
    "fault",
    [ModelRateLimitedError("m0", "acme", retry_after=30.0), ProviderUnavailableError("503"), OSError("no route")],
)
async def test_a_fault_that_ends_by_itself_is_not_told(tmp_path, fault) -> None:
    router, watch = _router(tmp_path, Provider(default=fault))

    assert await router.check("acme") == ""
    assert watch.told == {}


async def test_one_model_at_fault_is_not_the_provider(tmp_path) -> None:
    for first in (NO_CREDIT, ModelNotFoundError("m0", "acme")):
        router, watch = _router(tmp_path, Provider(m0=first, m1="OK"))
        assert await router.check("acme") == ""
        assert watch.told == {}


async def test_an_empty_reply_is_a_reply(tmp_path) -> None:
    router, _ = _router(tmp_path, Provider(default=ModelDegenerateError("m0", "acme")))

    assert await router.check("acme") == ""


async def test_a_free_model_that_answers_is_enough_with_no_bill_paid(tmp_path) -> None:
    provider = Provider(default=PaymentRequiredError("m0", "acme"), m1="OK")
    router, watch = _router(tmp_path, provider, free=("m1",))

    assert await router.check("acme") == ""
    assert watch.told == {}


async def test_credit_you_added_is_seen_at_the_next_check(tmp_path) -> None:
    provider = Provider(default=PaymentRequiredError("m0", "acme"))
    router, watch = _router(tmp_path, provider)
    assert await router.check("acme")

    provider.outcomes = {}

    assert await router.check("acme") == ""
    assert watch.told == {}


async def test_a_router_that_replaces_another_reports_where_the_old_one_did() -> None:
    """After a key was saved in Settings, the new router told nobody that a provider could not answer."""
    watch = Watch()
    old, new = ModelDispatcher([Provider()]), ModelDispatcher([])
    old.set_provider_watch(watch)
    old.set_model_sink(sink := object())
    watch.told["acme"] = "the old key was refused"

    new.take_over(old)

    assert new._provider_watch is watch and new._model_sink is sink
    assert watch.told == {}, "what the old key proved is over"
    assert await new.check_providers() == {}
