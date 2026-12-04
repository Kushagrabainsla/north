"""Selecting a model for one part of a task, and running the call.

This is the whole selection path in one place: take the part's chain, narrow it
to what this call needs, walk it honouring the scope of every failure, and record
what happened. Model choice never consults a name, a tier table or a pool.

It deliberately owns none of the plumbing around it - providers, cost and the
per-model success EMA stay with the dispatcher, which passes what this needs in.
That keeps "which model, and why" a thing you can read in one file.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from itertools import islice
from typing import Any

from inference.base import ProviderWatch
from inference.decisions import EXHAUSTED, FAILED, SUCCESS, DecisionLog, RoutingDecision
from inference.exceptions import (
    AllModelsRateLimitedError,
    ContextTooLargeError,
    ModelDegenerateError,
    ModelNotFoundError,
    PinnedModelUnavailableError,
    RequestRejectedError,
)
from inference.facts.catalog import FactsCatalog
from inference.facts.identity import canonical
from inference.facts.models import Entitlement
from inference.failure import Failure, OutageCorroboration, Scope, classify, invalid_response
from inference.model_policy import model_matches
from inference.models import CompletionRequest
from inference.routing.availability import AvailabilityView
from inference.routing.chain import Attempt, Candidate, ChainWalk, Requirements, context_of, narrow, why_no_answer
from inference.routing.parts import PartProfile, kind_of, profile_for, with_power

logger = logging.getLogger(__name__)

# Called with (model_id, provider_name, succeeded) after every attempt, so the
# dispatcher can keep its per-model success EMA without this module knowing it exists.
OutcomeSink = Callable[[str, str, bool], None]
# (model_id, provider, seconds, tokens_out) - one observed generation rate.
LatencySink = Callable[[str, str, float, int], None]
ProviderLookup = Callable[[str], Any]

# A walk that ends with every candidate merely cooling down is waited out and
# walked again, as often as the waits fit in this budget, rather than failing a call
# that would have worked a second later. Above it, the wait is the caller's to decide
# on and the error carries how long.
_MAX_INLINE_WAIT_SECONDS = 40.0
# At most this many walks for one call, so a provider that names a tiny wait each
# time cannot make one call into dozens of requests.
_MAX_WALKS = 8
# Cooldowns expire on a clock this process does not own, so the retry sleeps a
# little past the deadline rather than racing it.
_WAIT_GRACE_SECONDS = 0.5
# How long before asking again after an empty reply.
_EMPTY_REPLY_PAUSE_SECONDS = 1.0

# The small question that tells a provider at fault from a request at fault.
_CHECK_COMPONENT = "provider_check"
_CHECK_PROMPT = "Reply with the word OK."
_CHECK_MAX_TOKENS = 256
# How many models of one provider `check` asks: one model can be at fault alone.
_CHECK_ATTEMPTS = 4

# The faults of an account that stay until you correct them.
_NEEDS_YOU = frozenset({Scope.ACCOUNT_PAID, Scope.PROVIDER_AUTH})

# Distinguishes "the walk produced no answer" from a call that legitimately
# returned None.
_NO_RESULT = object()


class ChainRouter:
    """Routes one call by walking the chain for its part."""

    def __init__(
        self,
        catalog: FactsCatalog,
        decisions: DecisionLog,
        availability: AvailabilityView,
        provider_lookup: ProviderLookup,
        *,
        profiles: dict[str, PartProfile] | None = None,
        corroboration: OutageCorroboration | None = None,
        on_outcome: OutcomeSink | None = None,
        on_latency: LatencySink | None = None,
        demoted: Callable[[str], bool] | None = None,
        slow: Callable[[str], bool] | None = None,
        power: Callable[[str], str | None] | None = None,
        pinned: Callable[[str], str] | None = None,
    ) -> None:
        self._catalog = catalog
        self._decisions = decisions
        self._availability = availability
        self._provider_lookup = provider_lookup
        self._profiles = profiles or {}
        self._corroboration = corroboration or OutageCorroboration()
        self._on_outcome = on_outcome
        self._on_latency = on_latency
        self._demoted = demoted
        self._slow = slow
        # The model the user chose for a part's kind of work, and the power for one left
        # on Auto. Both take the part and are read live, so a change in Settings takes
        # effect on the next call rather than the next restart.
        self._pinned = pinned
        self._power = power
        self._watch: ProviderWatch | None = None

    @property
    def catalog(self) -> FactsCatalog:
        return self._catalog

    def set_provider_watch(self, watch: ProviderWatch | None) -> None:
        self._watch = watch

    def set_profiles(self, profiles: dict[str, PartProfile]) -> None:
        self._profiles = profiles

    def _is_wired(self, provider: str) -> bool:
        """True when *provider* is currently configured on this install."""
        return self._provider_lookup(provider) is not None

    @property
    def is_ready(self) -> bool:
        """False until a catalog exists, so the caller can keep the legacy path."""
        return not self._catalog.snapshot.is_empty

    # ---- selection ----

    def chain_for(self, component: str, requirements: Requirements) -> tuple[list[Candidate], PartProfile]:
        """The chain for *component*, narrowed to what this call needs.

        Raises :class:`ContextTooLargeError` when models qualify on capability but
        none has a window big enough, so the agent layer can compact and retry
        rather than being told, unhelpfully, that nothing is available. A prompt
        that only trips a provider's *payload* cap is a different problem with a
        different fix, and is never reported as a context overflow.
        """
        profile = profile_for(component, self._profiles)
        profile = with_power(profile, self._power(component) if self._power else None)
        full = self._only_pinned(component, self._catalog.chain_for(profile, self._demoted))
        eligible = narrow(
            full,
            Requirements(capabilities=requirements.capabilities, exclude=requirements.exclude),
        )
        if not eligible and requirements.exclude:
            # Excluding left nothing at all - the excluded model is the only one
            # that qualifies. Proceed without the exclusion rather than blocking
            # the task on model scarcity; the decision log records that it
            # happened, so a non-independent review is never a silent one.
            logger.warning(
                "Excluding %s left no candidates for %s - proceeding without the exclusion",
                sorted(requirements.exclude),
                profile.part,
            )
            # Dropped from `requirements` too, not just from this step: the final
            # narrow below applies them in full, and re-applying the exclusion
            # there emptied the chain again - so the call failed anyway, having
            # logged that it would not.
            requirements = replace(requirements, exclude=frozenset())
            eligible = narrow(full, Requirements(capabilities=requirements.capabilities))

        # Context and payload are separated deliberately. Compaction is the fix
        # for one and useless for the other, so conflating them had the agent
        # layer shorten its history and retry into the same wall.
        fits_context = narrow(
            eligible,
            Requirements(capabilities=requirements.capabilities, min_context=requirements.min_context),
        )
        if not fits_context and eligible and requirements.min_context:
            largest = max((context_of(c.facts, c.endpoints) or 0) for c in eligible)
            raise ContextTooLargeError(requirements.min_context, largest)
        return self._quickest_first(narrow(fits_context, requirements)), profile

    def _only_pinned(self, component: str, chain: list[Candidate]) -> list[Candidate]:
        """When the user chose a model for this part's kind of work, reduce the chain to it.

        A *hard* pin, unlike ``PartProfile.pinned_model``, which moves a model to
        the head and keeps the rest behind it. Falling back is right when north is
        choosing and wrong when the user has: the point of naming a model is that
        the answer came from that model, so a pin that cannot be honoured is an
        error rather than a preference north quietly declines.

        A candidate bundles every provider that serves one canonical model, so a
        provider-qualified pin (``"openai_codex:gpt-5.6-terra"``) must narrow a
        surviving candidate's endpoints down to the matching one(s), not just keep
        the whole bundle because one endpoint in it matched. Keeping the bundle
        let a rate limit or a billing failure on the named provider fall through
        to some other provider's endpoint for the same model - one the user never
        named and never authorised paying for. An unqualified pin (bare model
        name, no ``provider:`` prefix) names no provider to narrow to, so every
        endpoint for a matching model is kept.

        Requirements still apply afterwards. A pinned model too small for the part
        fails as a context overflow, which is the true reason, rather than being
        reported as an unavailable pin.
        """
        pin = (self._pinned(component) if self._pinned else "") or ""
        if not pin:
            return chain
        kept: list[Candidate] = []
        for candidate in chain:
            matching = tuple(e for e in candidate.endpoints if model_matches(pin, e.provider, e.provider_model_id))
            if not matching:
                continue
            kept.append(candidate if matching == candidate.endpoints else replace(candidate, endpoints=matching))
        if not kept:
            raise PinnedModelUnavailableError(
                f"Settings names {pin!r} for {kind_of(component).value}, which nothing in the model catalog "
                "matches. Choose another model in Settings > Models, or set that row to Auto."
            )
        return kept

    def _quickest_first(self, candidates: list[Candidate]) -> list[Candidate]:
        """Move models this install has measured as slow to the tail, order intact.

        Applied here rather than in ``build_chain`` because the catalog caches one
        chain per (profile, generation): folding speed in there would freeze the
        ordering at build time, and a model that turns slow an hour later would
        keep its place until the next catalog refresh. Ranking, never filtering -
        a slow model is still the right answer when it is the only one that
        qualifies.
        """
        if self._slow is None or len(candidates) < 2:
            return candidates
        quick = [c for c in candidates if not self._slow(c.canonical_id)]
        return quick + [c for c in candidates if self._slow(c.canonical_id)] if quick else candidates

    # ---- dispatch ----

    async def dispatch(
        self,
        *,
        component: str,
        requirements: Requirements,
        call_fn: Callable[[Any, str], Awaitable[Any]],
        is_valid: Callable[[Any], bool] | None = None,
        capability: str | None = None,
        task_id: str | None = None,
    ) -> Any:
        """Walk the chain for *component* until one endpoint returns a usable answer.

        A walk where nothing was left but cooling-down endpoints is waited out and
        walked again, while the waits fit in ``_MAX_INLINE_WAIT_SECONDS``: a model
        rate-limited for a tenth of a second is not a reason to fail a call. A
        server error cools its model for 0.5 s, then twice as long each time in a
        row, so a chain of one model tries again after 0.5, 1, 2, 4, 8 and 16 s, as
        the Anthropic SDK does. Once, one 502 failed a chat turn at once (issue #82,
        item 5). The chain is rebuilt after each wait, because what is available
        has changed.

        A request that its provider rejected fails with that error, if the provider answers
        other requests (issue #131). Reported as "no model could serve", it waited for ever.
        """
        waited = 0.0
        checked = False
        walks: list[ChainWalk] = []
        for walked in range(1, _MAX_WALKS + 1):
            result, walk, profile = await self._walk(component, requirements, call_fn, is_valid, capability, task_id)
            if result is not _NO_RESULT:
                return result
            walks.append(walk)
            rejection = None if checked else walk.rejection()
            if rejection is not None and rejection.error is not None:
                checked = True
                if await self._answers_other_requests(rejection):
                    raise rejection.error
            wait = walk.soonest_retry()
            if wait is None or wait <= 0 or walked == _MAX_WALKS:
                break
            pause = wait + _WAIT_GRACE_SECONDS
            if waited + pause > _MAX_INLINE_WAIT_SECONDS:
                break
            logger.info("Every candidate is cooling down - waiting %.1fs and walking again", wait)
            await asyncio.sleep(pause)
            waited += pause

        if self._watch is not None:
            for provider, why in why_no_answer(walks).items():
                self._watch.cannot_answer(provider, why)
        raise AllModelsRateLimitedError(
            f"No model could serve {profile.part} - {walk.exhaustion_summary(requirements)}",
            retry_after=walk.soonest_retry(),
        )

    async def _walk(
        self,
        component: str,
        requirements: Requirements,
        call_fn: Callable[[Any, str], Awaitable[Any]],
        is_valid: Callable[[Any], bool] | None,
        capability: str | None,
        task_id: str | None,
    ) -> tuple[Any, ChainWalk, PartProfile]:
        """One pass down the chain. Returns ``_NO_RESULT`` when it is exhausted."""
        chain, profile = self.chain_for(component, requirements)
        decision = RoutingDecision(
            part=profile.part,
            task_id=task_id,
            requirements=_describe(requirements, capability),
        )
        walk = ChainWalk(chain, self._availability, capability, self._is_wired)

        for attempt in walk.attempts():
            provider = self._provider_lookup(attempt.provider)
            if provider is None:  # pragma: no cover - the walk filters these out
                continue
            started = time.monotonic()
            try:
                result = await _asking_again_if_empty(call_fn, provider, attempt.model_id)
            except Exception as exc:
                failure = self._weighed(
                    classify(
                        exc,
                        model_id=attempt.model_id,
                        provider=attempt.provider,
                        capability=capability,
                        is_free=attempt.endpoint.is_free,
                    ),
                    attempt,
                )
                attempt.failed(failure, exc)
                if failure.scope is Scope.REQUEST:
                    # The caller's problem, not the model's: nothing is cooled and
                    # walking on would only repeat it.
                    decision.outcome = FAILED
                    self._decisions.record(_finish(decision, walk))
                    raise
                self._apply(failure, attempt)
                continue

            if is_valid is not None and not is_valid(result):
                failure = self._weighed(invalid_response(attempt.model_id, attempt.provider, capability), attempt)
                self._apply(failure, attempt)
                attempt.failed(failure)
                continue

            self._record_speed(attempt, time.monotonic() - started, result)
            self._succeed(attempt, capability)
            decision.chose(attempt.model_id, attempt.provider)
            self._decisions.record(_finish(decision, walk))
            return result, walk, profile

        decision.outcome = EXHAUSTED
        self._decisions.record(_finish(decision, walk))
        return _NO_RESULT, walk, profile

    async def _answers_other_requests(self, attempt: Attempt) -> bool:
        """Whether the provider that rejected a request answers a small, correct one on the same model.

        This is the evidence for whose fault a rejection is, and no word of the error is read. With
        no credit in the account the small request fails too, so the work waits for the provider.
        """
        try:
            if not await self._ask_small(attempt):
                return False
        except Exception as exc:
            logger.warning("%s rejected a request and does not answer a small one: %s", attempt.provider, exc)
            return False
        logger.warning("%s answers a small request, so the rejected one is at fault", attempt.provider)
        self._succeed(attempt)
        return True

    async def _ask_small(self, attempt: Attempt) -> bool:
        """Ask for a small answer from *attempt*'s model. False when its provider is not configured; else raises."""
        provider = self._provider_lookup(attempt.provider)
        if provider is None:
            return False
        question = CompletionRequest(
            prompt=_CHECK_PROMPT, component=_CHECK_COMPONENT, max_tokens=_CHECK_MAX_TOKENS, thinking=False
        )
        with contextlib.suppress(ModelDegenerateError):  # an empty reply is still a reply: it took the request
            await provider.complete(attempt.model_id, question)
        return True

    async def check(self, provider: str) -> str:
        """Why *provider* answers nothing until you correct it, for example no credit; "" in every other case.

        A limit or an outage ends by itself, so it is not a reason. What earlier calls found about the
        account is asked again, so credit you added is seen now.
        """
        chain = [
            replace(candidate, endpoints=own)
            for candidate in self._catalog.chain_for(profile_for(_CHECK_COMPONENT, self._profiles), self._demoted)
            if (own := tuple(e for e in candidate.endpoints if e.provider == provider))
        ]
        self._availability.entitlements.clear(provider)
        why = ""
        for attempt in islice(
            ChainWalk(chain, self._availability, is_wired=self._is_wired).attempts(), _CHECK_ATTEMPTS
        ):
            try:
                await self._ask_small(attempt)
            except Exception as exc:
                failure = classify(exc, model_id=attempt.model_id, provider=provider, is_free=attempt.endpoint.is_free)
                attempt.failed(failure, exc)
                self._apply(failure, attempt)
                if isinstance(exc, ModelNotFoundError):
                    continue
                if not isinstance(exc, RequestRejectedError) and failure.scope not in _NEEDS_YOU:
                    return ""
                why = why or failure.detail or failure.reason
                continue
            self._succeed(attempt)
            return ""
        if why and self._watch is not None:
            self._watch.cannot_answer(provider, why)
        return why

    # ---- outcome handling ----

    def _record_speed(self, attempt, seconds: float, result: Any) -> None:
        """Report how fast this endpoint actually generated, for later ranking.

        Only successful calls are timed. A call that failed says nothing about how
        quickly the model produces text, and a timeout would otherwise be recorded
        as the slowest result of all and tail a model for being unavailable rather
        than for being slow - which is what cooldowns are already for.
        """
        if self._on_latency is None:
            return
        tokens_out = getattr(result, "tokens_out", 0) or 0
        self._on_latency(attempt.model_id, attempt.provider, seconds, int(tokens_out))

    def _weighed(self, failure: Failure, attempt) -> Failure:
        """A capability failure from a model that has already served that capability is a hiccup.

        An empty reply reads as "cannot call tools" and suspended tool calling on the model for an
        hour. One that had made some 30 tool calls in the same task sent two, right after rate
        limits, and as the only model it stalled the task until it timed out (benchmark,
        2026-11-11). Such a model gets the short cooldown any passing failure gets.
        """
        if (
            failure.scope is Scope.MODEL_CAPABILITY
            and failure.capability
            and self._availability.has_served(attempt.endpoint, failure.capability)
        ):
            return replace(failure, scope=Scope.MODEL, capability=None)
        return failure

    def _succeed(self, attempt, capability: str | None = None) -> None:
        # Only persist entitlement when it actually changed. A paid call going
        # through is news exactly once - after that, rewriting every endpoint row
        # for the provider on every successful call would put a table update on
        # the inference path for no new information.
        was_restricted = self._availability.entitlements.entitlement_of(attempt.endpoint) is not Entitlement.UNKNOWN
        self._availability.record_success(attempt.endpoint, capability)
        self._corroboration.clear(attempt.provider)
        if self._watch is not None:
            self._watch.answers(attempt.provider)
        if was_restricted:
            # Only the tier that just answered is cleared. A free model working
            # says nothing about whether the paid tier has been funded.
            self._catalog.entitlement_updates(
                attempt.provider, Entitlement.OK, tier="free" if attempt.endpoint.is_free else "paid"
            )
        if self._on_outcome is not None:
            self._on_outcome(attempt.model_id, attempt.provider, True)

    # Which fact a capability failure contradicts. A capability north cannot map
    # onto a declared fact still gets its cooldown; it just has nothing to demote.
    _CAPABILITY_FIELDS: dict[str, str] = {
        "tool_calls": "supports_tools",
        "structured_output": "supports_structured",
        "reasoning": "supports_reasoning",
        "completion": "supports_completion",
    }

    def _apply(self, failure, attempt) -> None:
        """Act on one failure at its own scope, and no wider."""
        provider_down = False
        if failure.scope is Scope.MODEL_CAPABILITY and failure.capability:
            # The model was declared able to do this and could not. Observation
            # contradicts a declaration, but only with corroboration, so this
            # counts a witness and demotes the fact once enough agree.
            field = self._CAPABILITY_FIELDS.get(failure.capability)
            if field is not None:
                self._catalog.contradict(attempt.candidate.canonical_id, field, attempt.provider)
        if failure.scope is Scope.PROVIDER_DOWN:
            provider_down = self._corroboration.record(attempt.provider, attempt.model_id)
            if not provider_down:
                logger.info(
                    "Provider-level failure on %s/%s (%d of %d votes) - not enough to declare it down",
                    attempt.provider,
                    attempt.model_id,
                    self._corroboration.votes(attempt.provider),
                    self._corroboration.quorum,
                )
        self._availability.apply(failure, attempt.endpoint, provider_down=provider_down)
        if failure.scope is Scope.ACCOUNT_PAID:
            self._catalog.entitlement_updates(attempt.provider, Entitlement.NEEDS_BILLING, tier="paid")
        elif failure.scope is Scope.ACCOUNT_FREE:
            self._catalog.entitlement_updates(attempt.provider, Entitlement.FREE_SPENT, tier="free")
        elif failure.scope is Scope.PROVIDER_AUTH:
            self._catalog.entitlement_updates(attempt.provider, Entitlement.FORBIDDEN, tier="any")
        if self._on_outcome is not None and failure.scope is not Scope.REQUEST:
            self._on_outcome(attempt.model_id, attempt.provider, False)


async def _asking_again_if_empty(call_fn: Callable[[Any, str], Awaitable[Any]], provider: Any, model_id: str) -> Any:
    """One call, asked once more if the model sends nothing back.

    One empty reply says nothing about the model, yet it suspended tool calling for an hour;
    with one model pinned, that stalled the task for the hour. Two in a row count against it.
    """
    try:
        return await call_fn(provider, model_id)
    except ModelDegenerateError as exc:
        logger.info("%s sent an empty reply (%s) - asking again", model_id, exc.reason)
    await asyncio.sleep(_EMPTY_REPLY_PAUSE_SECONDS)
    return await call_fn(provider, model_id)


def requirements_from(
    *,
    estimated_tokens: int = 0,
    payload_chars: int = 0,
    needs_tools: bool = False,
    needs_structured: bool = False,
    needs_vision: bool = False,
    exclude_models: list[str] | None = None,
) -> Requirements:
    """Derive this call's own requirements from the request that was made.

    Nothing here is configured: a call carrying tools needs tool support, a
    prompt of N tokens needs an N-token window, ``json_mode`` needs structured
    output. A brand-new call site is routed sensibly without naming anything.
    """
    from inference.routing.parts import STRUCTURED, TOOLS, VISION

    capabilities: set[str] = set()
    if needs_tools:
        capabilities.add(TOOLS)
    if needs_structured:
        capabilities.add(STRUCTURED)
    if needs_vision:
        capabilities.add(VISION)
    excluded = {canonical(m) for m in (exclude_models or []) if m and m.strip()}
    return Requirements(
        capabilities=frozenset(capabilities),
        min_context=max(0, estimated_tokens),
        max_payload_chars=max(0, payload_chars),
        exclude=frozenset(excluded),
    )


def _describe(requirements: Requirements, capability: str | None) -> dict[str, object]:
    described: dict[str, object] = dict.fromkeys(sorted(requirements.capabilities), True)
    if requirements.min_context:
        described["context_window"] = requirements.min_context
    if requirements.exclude:
        described["excludes"] = sorted(requirements.exclude)
    if capability:
        described["capability"] = capability
    return described


def _finish(decision: RoutingDecision, walk: ChainWalk) -> RoutingDecision:
    decision.considered = walk.considered
    decision.skipped = [skip.as_dict() for skip in walk.skipped]
    # The stored list is capped, so the true total travels separately - otherwise
    # a reader counts 40 endpoints and concludes that is all north tried.
    # The endpoint that answered is not a skip, so it was counted in neither: every call answered
    # first time read "1 models · 0 endpoints · 0 called".
    answered = 1 if decision.outcome == SUCCESS else 0
    decision.endpoints = len(walk.skipped) + answered
    decision.attempted = sum(1 for skip in walk.skipped if skip.tried) + answered
    return decision
