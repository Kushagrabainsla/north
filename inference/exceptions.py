"""Inference-layer exceptions."""

from __future__ import annotations

from exceptions import NorthError


class InferenceError(NorthError):
    """Base class for inference-layer failures."""


class RoutingNotReadyError(InferenceError):
    """Routing was asked for a model before the catalog it ranks from had loaded.

    Its own class because it is the one inference failure that is nobody's fault
    and fixes itself: the facts catalog is fetched after startup, and until it
    lands there is no second router to answer instead - the pool router that used
    to cover this window was removed with its selection rules.
    """


class PinnedModelUnavailableError(InferenceError):
    """Manual routing named a model that nothing in the live catalog matches.

    Loud on purpose. Manual mode exists so that one model, and only that model,
    answers - a run that quietly fell back to another has answered a different
    question from the one that was asked, and the numbers from it are worthless.
    """


class AllModelsRateLimitedError(InferenceError):
    """Every candidate in the dispatch chain was exhausted."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class ModelRateLimitedError(InferenceError):
    """A specific (model, provider) pair returned a rate-limit response.

    ModelDispatcher catches this, applies a cooldown to that pair, and tries
    the next candidate in the chain. Never surfaces to callers.
    """

    def __init__(
        self,
        model_id: str,
        provider_name: str,
        retry_after: float | None = None,
        *,
        status_code: int | None = None,
        headers: dict[str, str] | None = None,
        body: dict | None = None,
    ) -> None:
        super().__init__(f"Rate limited: {model_id} on {provider_name}")
        self.model_id = model_id
        self.provider_name = provider_name
        # Seconds the provider asked us to wait (from a Retry-After header), if any.
        self.retry_after = retry_after
        # Raw response context, used to compute a precise reset time
        # (X-RateLimit-Reset, retry-after-ms, OpenRouter metadata.headers, etc.).
        self.status_code = status_code
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.body = body


class ModelDegenerateError(InferenceError):
    """A model returned an empty, degenerate, or upstream-failed response (e.g. native_finish_reason: network_error).

    ModelDispatcher catches this, applies a capability-specific or model cooldown, and tries
    the next candidate in the chain.
    """

    def __init__(
        self,
        model_id: str,
        provider_name: str,
        reason: str = "empty or degenerate response",
        *,
        status_code: int | None = None,
        headers: dict[str, str] | None = None,
        body: dict | None = None,
    ) -> None:
        super().__init__(f"Degenerate response from {model_id} on {provider_name}: {reason}")
        self.model_id = model_id
        self.provider_name = provider_name
        self.reason = reason
        self.status_code = status_code
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.body = body


class PaymentRequiredError(InferenceError):
    """A provider returned 402 - account has insufficient credits.

    ModelDispatcher applies a long cooldown to that (model, provider) pair
    and continues to the next candidate.
    """

    def __init__(
        self,
        model_id: str,
        provider_name: str,
        *,
        status_code: int | None = None,
        headers: dict[str, str] | None = None,
        body: dict | None = None,
    ) -> None:
        super().__init__(f"Payment required: {model_id} on {provider_name}")
        self.model_id = model_id
        self.provider_name = provider_name
        self.status_code = status_code
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.body = body


# The statuses that judge the request itself: not valid, too large, not processable.
_REJECTED_STATUSES = frozenset({400, 413, 422})


class RequestRejectedError(InferenceError):
    """A provider rejected this request. The status alone does not say whose fault that is.

    Anthropic reports an account with no credit as a 400, the same status as for a body
    that it cannot read. So the router asks the provider one small question before it
    decides (`ChainRouter._answers_other_requests`, issue #131): a provider that answers
    it is well, and the request is at fault and fails with this error.
    """

    def __init__(self, message: str, *, status_code: int | None = None, body: dict | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def error_for_status(message: str, status_code: int, body: object = None) -> InferenceError:
    """The error for an HTTP status that no more specific error covers. *body* is the provider's reply."""
    if status_code in _REJECTED_STATUSES:
        return RequestRejectedError(message, status_code=status_code, body=body if isinstance(body, dict) else None)
    return InferenceError(message)


class PayloadTooLargeError(RequestRejectedError):
    """The provider rejected the request as too large (HTTP 413).

    This is permanent for the current prompt - retrying with backoff never helps
    (unlike a 429 rate limit). The dispatcher records a cooldown and routes to the
    next candidate. Some free-tier providers (e.g. Groq free) cap total request size
    far below north's system-prompt + context, so they simply cannot serve normal
    prompts and should be skipped in favour of models that accept the payload.
    """

    def __init__(
        self,
        model_id: str,
        provider_name: str,
        *,
        status_code: int | None = None,
        headers: dict[str, str] | None = None,
        body: dict | None = None,
    ) -> None:
        super().__init__(f"Payload too large: {model_id} on {provider_name}")
        self.model_id = model_id
        self.provider_name = provider_name
        self.status_code = status_code
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.body = body


class ModelRefusedError(RequestRejectedError):
    """The provider refused to serve *this request* (HTTP 403).

    A content rule, a data policy, a region block - a fact about the request and
    this endpoint, not about the account. It used to be read as a payment
    failure, which put the model behind a 24-hour money hold that paying could
    not have lifted.

    Typed rather than left as a bare :class:`InferenceError` so the status code
    and the provider's own words survive into the decision log, where a person
    can see what was actually refused.
    """

    def __init__(
        self,
        model_id: str,
        provider_name: str,
        *,
        status_code: int | None = None,
        headers: dict[str, str] | None = None,
        body: dict | None = None,
    ) -> None:
        super().__init__(f"Request refused: {model_id} on {provider_name}")
        self.model_id = model_id
        self.provider_name = provider_name
        self.status_code = status_code
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.body = body


class ProviderAuthError(InferenceError):
    """A provider rejected the request with a hard auth/billing failure.

    ModelDispatcher treats this as a provider-level circuit-breaker event and
    stops routing new models to that provider until the breaker expires.
    """


class ProviderUnavailableError(InferenceError):
    """A provider has an infrastructure-level outage (502/503/504 or network drop).

    ModelDispatcher treats this as a provider-level circuit-breaker event and
    applies provider-level degradation.
    """


class ModelNotFoundError(InferenceError):
    """A model does not exist or has been retired on the provider (HTTP 404).

    ModelDispatcher applies a long cooldown to that specific (model, provider) pair
    without degrading the overall provider.
    """

    def __init__(
        self,
        model_id: str,
        provider_name: str,
        *,
        status_code: int | None = 404,
        headers: dict[str, str] | None = None,
        body: dict | None = None,
    ) -> None:
        super().__init__(f"Model not found: {model_id} on {provider_name}")
        self.model_id = model_id
        self.provider_name = provider_name
        self.status_code = status_code
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.body = body


class ContextTooLargeError(InferenceError):
    """Input exceeds every available model's context window.

    Raised by ModelDispatcher when no candidate survives the context filter.
    AgenticLLMAgent catches this, compacts history to keep_recent=1, and retries.
    """

    def __init__(self, estimated_tokens: int, largest_context: int) -> None:
        super().__init__(
            f"Input (~{estimated_tokens:,} tokens) exceeds the largest available "
            f"context window ({largest_context:,} tokens) - compact and retry"
        )
        self.estimated_tokens = estimated_tokens
        self.largest_context = largest_context


class EmbeddingCountMismatchError(InferenceError):
    """A provider returned a different number of vectors than texts sent.

    Callers zip the result against their own lists (skills, tool descriptions,
    code chunks), so a short response would silently shift every later vector
    onto the wrong item. Raised instead, so the caller falls back rather than
    ranking against a corrupted mapping.
    """

    def __init__(self, expected: int, received: int) -> None:
        super().__init__(f"Embedding provider returned {received} vectors for {expected} texts")
        self.expected = expected
        self.received = received


class PoolRefreshError(InferenceError):
    """Failed to fetch the live model list from a provider."""


class TranscriptionError(InferenceError):
    """Audio transcription failed."""


# Resources whose absence freezes work rather than failing it (CODING_STYLE §13.5,
# #34). They come back - a cooldown ends, an account gets credit, a provider
# recovers, the network returns - so work waiting on them resumes rather than dying.
_WAITING_FOR_A_MODEL = (
    AllModelsRateLimitedError,
    PaymentRequiredError,
    ProviderAuthError,
    ModelRateLimitedError,
    ProviderUnavailableError,
)

# What `missing_resource` names for the two resources it finds from an error's type.
A_MODEL = "a model"
THE_NETWORK = "the network"


class WaitingFor(Exception):
    """Work that cannot run yet because *resource* is missing, and will run when it is back.

    For a resource that is not a model or the network: the nightly check waits
    for an awake laptop, rather than running in the minute macOS wakes a closed
    one to fetch mail.
    """

    def __init__(self, resource: str, message: str) -> None:
        super().__init__(message)
        self.resource = resource


# Connection-level failures of the HTTP clients north uses, by name, so this
# module does not import them.
_NETWORK_ERROR_NAMES = frozenset({"ConnectError", "ConnectTimeout", "NetworkError", "ReadError", "RemoteProtocolError"})


def missing_resource(exc: BaseException) -> str:
    """What missing resource stopped this work ("a model", "the network"), or "" for a real failure.

    The one rule for a failure, in all of north (issue #131): work whose resource is
    missing waits and is tried again, and any other failure fails with its error. No
    caller decides this by itself, from an error's class or its words: seven places
    did, and they did not agree (`tests/unit/architecture/test_missing_resource.py`).

    Walks the cause chain, so a wrapped error is recognised. A pinned model the
    catalog does not know is not in here: that is a setting to fix, not a resource
    that will come back.
    """
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, _WAITING_FOR_A_MODEL):
            return A_MODEL
        if isinstance(current, WaitingFor):
            return current.resource
        if isinstance(current, ConnectionError) or type(current).__name__ in _NETWORK_ERROR_NAMES:
            return THE_NETWORK
        current = current.__cause__ or current.__context__
    return ""
