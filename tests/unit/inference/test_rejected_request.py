"""Issue #131: a request that its provider rejects fails with its error, if the provider answers other requests.

Anthropic reports "no credit" as a 400, the same status as for a body it cannot read. North took each 400
for "no model could serve", so a defect in north's own request waited for ever and nobody saw it.
"""

from __future__ import annotations

import httpx
import pytest

from inference import exceptions
from inference.cooldowns import CooldownStore
from inference.decisions import DecisionLog
from inference.exceptions import (
    AllModelsRateLimitedError,
    InferenceError,
    ModelDegenerateError,
    ModelRateLimitedError,
    ModelRefusedError,
    PayloadTooLargeError,
    RequestRejectedError,
    error_for_status,
    missing_resource,
)
from inference.facts.catalog import FactsCatalog
from inference.facts.models import Endpoint, ModelFacts
from inference.facts.store import ModelFactsStore
from inference.provider_health import ProviderHealthTracker
from inference.providers.anthropic_provider import _reraise_as_north_error
from inference.routing.availability import AvailabilityView, EntitlementLedger
from inference.routing.chain import Requirements
from inference.routing.router import ChainRouter

REJECTED = RequestRejectedError("acme returned 400 for big: error parsing the body", status_code=400)


class Provider:
    """Answers each model as the test says. `complete` is the small request that north checks with."""

    def __init__(self, answers: dict[str, object], small: object = "OK") -> None:
        self._answers = answers
        self._small = small
        self.calls: list[str] = []
        self.checks: list[str] = []

    async def respond(self, model_id: str) -> object:
        self.calls.append(model_id)
        return self._give(self._answers[model_id])

    async def complete(self, model_id: str, request) -> object:
        self.checks.append(model_id)
        return self._give(self._small)

    @staticmethod
    def _give(outcome: object) -> object:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _router(tmp_path, provider: Provider, models: tuple[str, ...]) -> ChainRouter:
    catalog = FactsCatalog(ModelFactsStore(tmp_path / "models.db"))
    catalog._publish(
        {model: ModelFacts(model) for model in models},
        [Endpoint(model, "acme", model, 1e-6 * (place + 1), 1e-6) for place, model in enumerate(models)],
    )
    availability = AvailabilityView(CooldownStore(), ProviderHealthTracker(), EntitlementLedger())
    return ChainRouter(catalog, DecisionLog(tmp_path / "models.db"), availability, {"acme": provider}.get)


async def _ask(router: ChainRouter) -> object:
    async def call(provider: Provider, model_id: str) -> object:
        return await provider.respond(model_id)

    return await router.dispatch(component="coder:compact", requirements=Requirements(), call_fn=call)


@pytest.fixture(autouse=True)
def _no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("inference.routing.router._MAX_INLINE_WAIT_SECONDS", 0.0)


@pytest.mark.parametrize(
    "error",
    [REJECTED, PayloadTooLargeError("big", "acme", status_code=413), ModelRefusedError("big", "acme", status_code=403)],
    ids=lambda error: type(error).__name__,
)
async def test_a_rejected_request_fails_with_its_error_when_the_provider_answers_others(tmp_path, error) -> None:
    provider = Provider({"big": error})

    with pytest.raises(type(error)) as caught:
        await _ask(_router(tmp_path, provider, ("big",)))

    assert caught.value is error
    assert missing_resource(caught.value) == "", "the work fails and does not wait"
    assert provider.calls == ["big"] and provider.checks == ["big"]


async def test_the_work_waits_when_the_provider_answers_nothing(tmp_path) -> None:
    """An account with no credit: the small request gets the same 400."""
    no_credit = RequestRejectedError("acme returned 400 for big: credit balance is too low", status_code=400)
    provider = Provider({"big": no_credit}, small=no_credit)

    with pytest.raises(AllModelsRateLimitedError) as caught:
        await _ask(_router(tmp_path, provider, ("big",)))

    assert missing_resource(caught.value) == "a model"


async def test_an_empty_reply_to_the_small_request_is_a_reply(tmp_path) -> None:
    provider = Provider({"big": REJECTED}, small=ModelDegenerateError("big", "acme"))

    with pytest.raises(RequestRejectedError):
        await _ask(_router(tmp_path, provider, ("big",)))


async def test_a_request_that_the_next_model_takes_needs_no_check(tmp_path) -> None:
    provider = Provider({"big": REJECTED, "small": "answer"})

    assert await _ask(_router(tmp_path, provider, ("big", "small"))) == "answer"
    assert provider.checks == []


async def test_a_model_that_only_cools_down_may_take_it_so_the_work_waits(tmp_path) -> None:
    provider = Provider({"big": REJECTED, "small": ModelRateLimitedError("small", "acme", retry_after=300)})

    with pytest.raises(AllModelsRateLimitedError):
        await _ask(_router(tmp_path, provider, ("big", "small")))

    assert provider.checks == []


async def test_a_free_allowance_that_resets_may_take_it_so_the_work_waits(tmp_path) -> None:
    """Dec 8: every Codex model spent until 00:28, and one small model refused the request as too large.

    North blamed the request and paused the flow. The spent models come back by themselves, so it waits.
    """
    provider = Provider({"small": PayloadTooLargeError("small", "acme", status_code=413)})
    catalog = FactsCatalog(ModelFactsStore(tmp_path / "models.db"))
    catalog._publish(
        {model: ModelFacts(model) for model in ("strong", "small")},
        [Endpoint("strong", "acme", "strong", 0.0, 0.0), Endpoint("small", "acme", "small", 1e-6, 1e-6)],
    )
    entitlements = EntitlementLedger()
    entitlements.free_spent("acme", "free allowance spent", resets_in=3 * 3600)
    availability = AvailabilityView(CooldownStore(), ProviderHealthTracker(), entitlements)
    router = ChainRouter(catalog, DecisionLog(tmp_path / "models.db"), availability, {"acme": provider}.get)

    with pytest.raises(AllModelsRateLimitedError) as caught:
        await _ask(router)

    assert missing_resource(caught.value) == "a model"
    assert provider.calls == ["small"] and provider.checks == [], "nothing blames the request"


def test_a_spent_free_allowance_says_when_it_resets_and_a_billing_block_does_not() -> None:
    entitlements = EntitlementLedger()
    availability = AvailabilityView(CooldownStore(), ProviderHealthTracker(), entitlements)
    free = Endpoint("m", "acme", "m", 0.0, 0.0)
    paid = Endpoint("m", "acme", "m", 1e-6, 1e-6)
    entitlements.free_spent("acme", "free allowance spent", resets_in=600)
    entitlements.needs_billing("acme", "no credit")

    assert 590 < availability.retry_after(free) <= 600
    assert availability.retry_after(paid) is None, "paying ends it, not waiting"

    entitlements.free_spent("acme", "free allowance spent", resets_in=None)
    assert availability.retry_after(free) is None, "north's own guess at a reset is not a reported one"


async def test_a_bad_request_does_not_hold_back_the_next_one(tmp_path) -> None:
    provider = Provider({"big": REJECTED})
    router = _router(tmp_path, provider, ("big",))
    with pytest.raises(RequestRejectedError):
        await _ask(router)

    assert router._availability._cooldowns._strikes == {}, "the model answered, so its failures do not add up"


@pytest.mark.parametrize(("status", "rejected"), [(400, True), (413, True), (422, True), (408, False), (500, False)])
def test_only_a_status_that_judges_the_request_is_a_rejection(status: int, rejected: bool) -> None:
    error = error_for_status("acme said no", status)

    assert isinstance(error, InferenceError)
    assert isinstance(error, RequestRejectedError) is rejected


def test_a_400_from_anthropic_is_a_rejection() -> None:
    import anthropic

    response = httpx.Response(400, request=httpx.Request("POST", "https://example.test"))
    bad = anthropic.BadRequestError("error parsing the body", response=response, body=None)

    with pytest.raises(RequestRejectedError) as caught:
        _reraise_as_north_error(bad, "claude", "anthropic")

    assert caught.value.status_code == 400


def test_a_rejection_is_not_an_error_that_means_no_model() -> None:
    assert not issubclass(RequestRejectedError, exceptions._WAITING_FOR_A_MODEL)
