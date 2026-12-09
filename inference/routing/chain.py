"""Building the candidate chain for a part, and walking it.

A chain is **every** model that qualifies for a part, ordered best first. Not a
top-N and not a pool: the free tier is simply the tail of the same list. The old
router kept two lists - an exclusion-filtered primary and an unfiltered
free-tier fallback - and that is how a reviewer forced off the coder's model
silently got it back the moment the primary list ran dry. One list cannot drift
out of sync with itself.

Ordering uses **one axis** per part, with cost as a filter and a tie-break.
Quality and cost are never blended into a single number - doing that trades
correctness for money at a rate nobody chose.

The order is deterministic. The same part on the same catalog produces the same
chain, which is what makes the decision log worth reading, and which also makes
per-task model stickiness redundant: the chain already yields a stable winner.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace

from inference.exceptions import ModelDegenerateError, RequestRejectedError
from inference.facts.merge import ScorePrior
from inference.facts.models import Endpoint, ModelFacts
from inference.failure import Failure, Scope
from inference.model_policy import model_matches
from inference.routing.availability import AvailabilityView
from inference.routing.parts import REQUIREMENT_TO_FIELD, VISION, PartProfile

logger = logging.getLogger(__name__)

# How many distinct models one provider may rate-limit in a single walk before
# the walk stops offering it. One is about a model; a run of them is about the
# account, and no wording is needed to tell the difference.
_PROVIDER_STRIKES = 3


@dataclass(frozen=True, slots=True)
class Requirements:
    """What this specific call needs, on top of what the part's profile asks for.

    Derived from the request itself - a call carrying tools needs tool support, a
    47k-token prompt needs a 47k window, ``json_mode`` needs structured output -
    so a new call site is routed sensibly without naming anything.
    """

    capabilities: frozenset[str] = frozenset()
    min_context: int = 0
    max_payload_chars: int = 0
    exclude: frozenset[str] = frozenset()

    def merged_with(self, profile: PartProfile) -> Requirements:
        return Requirements(
            capabilities=self.capabilities | profile.requires,
            min_context=max(self.min_context, profile.min_context),
            max_payload_chars=self.max_payload_chars,
            exclude=self.exclude,
        )


@dataclass(frozen=True, slots=True)
class Candidate:
    """One model in a chain, with every endpoint that can serve it."""

    facts: ModelFacts
    endpoints: tuple[Endpoint, ...]
    score: float

    @property
    def canonical_id(self) -> str:
        return self.facts.canonical_id

    @property
    def price(self) -> float:
        return min((e.price for e in self.endpoints), default=float("inf"))


def context_of(facts: ModelFacts, endpoints: Sequence[Endpoint]) -> int | None:
    """The most tokens this model can be sent through *endpoints*, or None if unknown.

    That is the largest context window anyone claims for the model, unless every
    endpoint has a limit of its own: then no endpoint accepts more than the largest
    limit, whatever the model supports.
    """
    windows = [w for w in (facts.value("context_window"), *(e.context_window for e in endpoints)) if w]
    window = max(windows) if windows else None
    limits = [e.context_limit for e in endpoints if e.context_limit]
    if not endpoints or len(limits) < len(endpoints):
        return window
    return min(max(limits), window) if window else max(limits)


def within_limits(candidate: Candidate, min_context: int) -> Candidate | None:
    """*candidate* without the endpoints whose own limit is below *min_context*, or None if none is left."""
    if not min_context:
        return candidate
    kept = tuple(e for e in candidate.endpoints if not e.context_limit or e.context_limit >= min_context)
    if len(kept) == len(candidate.endpoints):
        return candidate
    return replace(candidate, endpoints=kept) if kept else None


def meets(facts: ModelFacts, endpoints: Sequence[Endpoint], requirements: Requirements) -> str | None:
    """None when the model qualifies, else the requirement it fails.

    Two rules meet here. A capability a source *declared false* excludes the
    model - declarations are believed in both directions. A capability nobody
    mentioned does not: unknown is not exclusion, or every model the sources
    ignore would be unreachable.
    """
    # A chain only ever serves completions and tool calls, so this is not a
    # per-part requirement - it is what a chain *is*. Embedding, transcription,
    # image and moderation models sit in the same catalogs and registries, and a
    # part that states no capability requirement would otherwise rank them
    # alongside chat models; ordered cheapest-first they win, because they are
    # cheap. Left unguarded this put Whisper at the head of the compaction chain.
    if facts.get("supports_completion") is not None and not facts.value("supports_completion"):
        return "not a completion model"
    for requirement in requirements.capabilities:
        if requirement == VISION:
            if facts.get("input_modalities") is not None and not facts.supports_vision():
                return "no image input"
            continue
        field_name = REQUIREMENT_TO_FIELD.get(requirement)
        if field_name is None:
            continue
        if facts.get(field_name) is not None and not facts.value(field_name):
            return f"no {requirement}"
    if requirements.min_context:
        window = context_of(facts, endpoints)
        if window is not None and window < requirements.min_context:
            return f"context {window:,} < {requirements.min_context:,}"
    if requirements.max_payload_chars and all(
        e.max_payload_chars is not None and e.max_payload_chars < requirements.max_payload_chars for e in endpoints
    ):
        return "payload cap too small"
    return None


def build_chain(
    profile: PartProfile,
    requirements: Requirements,
    facts: dict[str, ModelFacts],
    endpoints_by_model: dict[str, list[Endpoint]],
    prior: ScorePrior,
    *,
    floor: float | None = None,
    demoted: Callable[[str], bool] | None = None,
) -> list[Candidate]:
    """Every qualifying model for this part, ordered best first.

    *floor* is the minimum score for a cheapest-first part, already resolved from
    a percentile of the live catalog by the caller. *demoted* marks models this
    install has first-party negative evidence about.

    Neither removes a model: both send it to the chain's tail, because "worse
    here" is not "unusable". A floor that excluded outright made north unusable
    the moment its funded models went away - every above-floor model returned
    NEEDS_BILLING, the free tail was never in the chain to fall back to, and the
    planner failed, which fails every non-trivial task. Ranked last, a lesser
    model is only ever reached when nothing better can answer at all.
    """
    combined = requirements.merged_with(profile)
    score_field = profile.order_by if profile.ranks_by_score else profile.floor_field

    preferred: list[Candidate] = []
    below_floor: list[Candidate] = []
    for canonical_id, record in facts.items():
        endpoints = endpoints_by_model.get(canonical_id)
        if not endpoints:
            continue  # no live provider serves it; a fact without an endpoint is trivia
        if canonical_id in combined.exclude:
            continue
        if meets(record, endpoints, combined) is not None:
            continue
        cheapest = min((e.price for e in endpoints), default=float("inf"))
        if profile.max_price is not None and cheapest > profile.max_price:
            continue
        raw = record.value(score_field)
        score = float(raw) if raw is not None else prior(cheapest)
        candidate = Candidate(record, tuple(endpoints), score)
        if floor is not None and score < floor:
            below_floor.append(candidate)
        else:
            preferred.append(candidate)

    def _ordered(tier: list[Candidate]) -> list[Candidate]:
        if profile.ranks_by_score:
            tier.sort(key=lambda c: (-c.score, c.price, c.canonical_id))
        else:
            tier.sort(key=lambda c: (c.price, -c.score, c.canonical_id))
        if demoted is None:
            return tier
        return [c for c in tier if not demoted(c.canonical_id)] + [c for c in tier if demoted(c.canonical_id)]

    return _pin_first(_ordered(preferred) + _ordered(below_floor), profile.pinned_model)


def _pin_first(chain: list[Candidate], pinned_model: str | None) -> list[Candidate]:
    """Move a manually pinned model to the head. A deliberate override wins."""
    if not pinned_model:
        return chain
    matched = {
        c.canonical_id
        for c in chain
        if any(model_matches(pinned_model, e.provider, e.provider_model_id) for e in c.endpoints)
    }
    if not matched:
        logger.info("Pinned model %r matches nothing in the current chain - ignoring the pin", pinned_model)
        return chain
    # Partitioned by id rather than by candidate equality: comparing whole fact
    # records for membership is quadratic over a chain of several hundred models.
    return [c for c in chain if c.canonical_id in matched] + [c for c in chain if c.canonical_id not in matched]


@dataclass(slots=True)
class Attempt:
    """One (model, endpoint) the walk is offering. The caller reports the outcome."""

    candidate: Candidate
    endpoint: Endpoint
    failure: Failure | None = None
    error: Exception | None = None

    def failed(self, failure: Failure, error: Exception | None = None) -> None:
        self.failure = failure
        self.error = error

    @property
    def model_id(self) -> str:
        return self.endpoint.provider_model_id

    @property
    def provider(self) -> str:
        return self.endpoint.provider


@dataclass(slots=True)
class Skip:
    """One candidate the walk passed over, and why. Goes straight to the log.

    ``retry_after`` travels alongside the reason rather than inside it: a caller
    that needs to know how long to wait must never have to parse it back out of
    text written for a person to read.

    ``tried`` separates the two ways a candidate can be passed over, which look
    identical once they are both called "skipped": north *called* this endpoint
    and it failed, or north never called it because it was already known to be
    unavailable. Only the first kind cost a request, and only the first kind
    carries a status code the provider chose.
    """

    model: str
    provider: str
    reason: str
    retry_after: float | None = None
    tried: bool = False
    status_code: int | None = None
    detail: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "model": self.model,
            "provider": self.provider,
            "reason": self.reason,
            "tried": self.tried,
            "status_code": self.status_code,
            "detail": self.detail,
            "retry_after": self.retry_after,
        }


@dataclass(slots=True)
class ChainWalk:
    """Walks a chain, honouring the scope of each failure.

    A failure about *this model* moves to the next model. A failure about the
    *account* or the *provider* moves to the next provider for the same model -
    the model was never the problem. A failure about the *request* is the
    caller's to handle and stops the walk.

    ``is_wired`` reports whether a provider is currently configured. An endpoint
    on a provider that is not is *skipped*, never *failed*: a model is not at
    fault for being listed against a key the user removed, and treating that as a
    model failure skipped every other endpoint it had.

    A tier that rate-limits :data:`_PROVIDER_STRIKES` distinct models is **stood
    down for the rest of this walk**. Per-model cooldowns are the right memory
    for one paced model and no memory at all across a chain of three hundred,
    which is how a single greeting became twenty-six refusals from one provider.
    The stand-down lives and dies with the walk: nothing is cooled, and the next
    call starts with a clean opinion of everyone.

    It is held per (provider, tier), never per provider, for the same reason the
    entitlement ledger is: a fact about one tier is not a fact about the free
    models sitting behind the same key.
    """

    chain: Sequence[Candidate]
    availability: AvailabilityView
    capability: str | None = None
    is_wired: Callable[[str], bool] | None = None
    considered: int = 0
    skipped: list[Skip] = field(default_factory=list)
    # The attempts whose provider rejected the request itself.
    rejected: list[Attempt] = field(default_factory=list)
    # The providers that replied, with nothing north could use. They are not at fault for the walk's end.
    replied: set[str] = field(default_factory=set)
    # (provider, is_free) -> why that tier is standing down for the rest of this walk
    stood_down: dict[tuple[str, bool], str] = field(default_factory=dict)
    # (provider, is_free) -> the distinct models that tier has rate-limited
    _strikes: dict[tuple[str, bool], set[str]] = field(default_factory=dict)

    def _endpoints_of(self, candidate: Candidate) -> list[Endpoint]:
        """Cheapest healthy endpoint first - price is the only reason to prefer one."""
        return sorted(candidate.endpoints, key=lambda e: (e.price, -(e.uptime or 0.0), e.provider))

    def attempts(self) -> Iterator[Attempt]:
        for candidate in self.chain:
            self.considered += 1
            for endpoint in self._endpoints_of(candidate):
                if self.is_wired is not None and not self.is_wired(endpoint.provider):
                    self.skipped.append(Skip(endpoint.provider_model_id, endpoint.provider, "provider not configured"))
                    continue
                reason = self._stand_down_reason(endpoint) or self.availability.skip_reason(endpoint, self.capability)
                if reason is not None:
                    self.skipped.append(
                        Skip(
                            endpoint.provider_model_id,
                            endpoint.provider,
                            reason,
                            self.availability.retry_after(endpoint),
                        )
                    )
                    continue
                attempt = Attempt(candidate, endpoint)
                yield attempt
                if attempt.failure is None:
                    return  # the caller kept the result
                self.skipped.append(
                    Skip(
                        endpoint.provider_model_id,
                        endpoint.provider,
                        attempt.failure.reason,
                        # The provider's own wait, or else the cooldown the caller just set,
                        # so a failure that named no wait can still be waited out.
                        attempt.failure.retry_after or self.availability.retry_after(endpoint),
                        tried=True,
                        status_code=attempt.failure.status_code,
                        detail=attempt.failure.detail,
                    )
                )
                if attempt.error is None or isinstance(attempt.error, ModelDegenerateError):
                    self.replied.add(attempt.provider)
                if isinstance(attempt.error, RequestRejectedError):
                    self.rejected.append(attempt)
                self._note_against_provider(attempt.failure, endpoint)
                if attempt.failure.scope is Scope.REQUEST:
                    return
                if attempt.failure.scope in (Scope.MODEL, Scope.MODEL_CAPABILITY):
                    break  # this model is the problem; try the next model
                # ACCOUNT_* / PROVIDER_*: the model is fine, this provider is not.

    def _stand_down_reason(self, endpoint: Endpoint) -> str | None:
        """Why this walk has stopped offering *endpoint*'s tier, if it has."""
        return self.stood_down.get((endpoint.provider, endpoint.is_free))

    def _note_against_provider(self, failure: Failure, endpoint: Endpoint) -> None:
        """Count a run of rate limits against one tier, and stand it down at the threshold.

        Only rate limits, because only they are uncovered. An account-wide or
        provider-wide failure is already recorded by :class:`AvailabilityView` the
        moment the caller applies it, so the very next endpoint on that tier is
        skipped with the entitlement's own reason - repeating that judgement here
        would shadow a durable fact with a vaguer copy of itself.

        A model-level rate limit records nothing beyond a cooldown on that one
        model, which is right for one model and useless across a chain of three
        hundred. One model being paced is about that model; three of them is the
        provider pacing the account, and counting says so without anyone having
        to recognise the wording of a refusal.
        """
        if failure.scope is not Scope.MODEL or failure.retry_after is None:
            return
        tier = (endpoint.provider, endpoint.is_free)
        struck = self._strikes.setdefault(tier, set())
        struck.add(failure.model_id)
        if len(struck) >= _PROVIDER_STRIKES:
            self.stood_down[tier] = f"rate limited on {len(struck)} models (stood down for this walk)"

    def rejection(self) -> Attempt | None:
        """The attempt whose provider rejected the request, if no other endpoint can take the request soon.

        An endpoint that only cools down may accept it, so that is worth the wait.
        """
        refused = {(attempt.model_id, attempt.provider) for attempt in self.rejected}
        if any(skip.retry_after and (skip.model, skip.provider) not in refused for skip in self.skipped):
            return None
        return self.rejected[0] if self.rejected else None

    def soonest_retry(self) -> float | None:
        """The shortest wait any skipped candidate named, so callers back off usefully."""
        waits = [skip.retry_after for skip in self.skipped if skip.retry_after]
        return min(waits) if waits else None

    def exhaustion_summary(self, requirements: Requirements | None = None) -> str:
        """Why the whole chain came to nothing, in the words of the skips themselves.

        "47 considered: 30 need billing, 12 rate-limited, 5 context too small" is
        actionable. "All 47 candidates exhausted" is not. An empty chain is a
        different answer again - nothing *qualified* - so it names the requirement
        that emptied it rather than reporting zero of something.
        """
        if not self.chain:
            return f"no model meets this part's requirements ({_describe_requirements(requirements)})"
        if not self.skipped:
            return f"{self.considered} considered, none reachable"
        tally: dict[str, int] = {}
        for skip in self.skipped:
            tally[skip.reason] = tally.get(skip.reason, 0) + 1
        ranked = sorted(tally.items(), key=lambda item: (-item[1], item[0]))
        detail = ", ".join(f"{count} {reason}" for reason, count in ranked[:5])
        # Two units in one sentence: `considered` counts models, the skips count
        # endpoints, and one model has many. Reported bare, "114 considered: 151
        # NEEDS_BILLING" reads as impossible and sent a reader hunting a bug that
        # was not there.
        return f"{self.considered} models / {len(self.skipped)} endpoints: {detail}"


def why_no_answer(walks: Sequence[ChainWalk]) -> dict[str, str]:
    """Each provider that gave one call no answer, and why: its own sentence where it was called."""
    called: dict[str, str] = {}
    known: dict[str, str] = {}
    for walk in walks:
        for skip in walk.skipped:
            if walk.is_wired is not None and not walk.is_wired(skip.provider):
                continue
            (called if skip.tried else known).setdefault(skip.provider, skip.detail or skip.reason)
    replied = {provider for walk in walks for provider in walk.replied}
    return {provider: why for provider, why in (known | called).items() if provider not in replied}


def _describe_requirements(requirements: Requirements | None) -> str:
    """The requirements in the words a person would use to check them."""
    if requirements is None:
        return "none stated"
    parts = sorted(requirements.capabilities)
    if requirements.min_context:
        parts.append(f"context >= {requirements.min_context:,}")
    if requirements.max_payload_chars:
        parts.append(f"payload <= {requirements.max_payload_chars:,} chars")
    if requirements.exclude:
        parts.append(f"excluding {', '.join(sorted(requirements.exclude))}")
    return ", ".join(parts) or "none stated"


def narrow(chain: Sequence[Candidate], requirements: Requirements) -> list[Candidate]:
    """Filter a cached chain down to what *this* call needs, preserving its order.

    A part's chain depends only on the catalog, so it is built once per refresh.
    What changes per call - the prompt's size, the models a caller excluded - only
    ever removes entries, and removing entries from an ordered list leaves it
    ordered. That keeps the hot path free of scoring, sorting and SQLite.
    """
    if not (
        requirements.capabilities or requirements.min_context or requirements.max_payload_chars or requirements.exclude
    ):
        return list(chain)
    qualified = (
        within_limits(candidate, requirements.min_context)
        for candidate in chain
        if candidate.canonical_id not in requirements.exclude
        and meets(candidate.facts, candidate.endpoints, requirements) is None
    )
    return [candidate for candidate in qualified if candidate is not None]
