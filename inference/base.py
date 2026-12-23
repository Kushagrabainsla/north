"""Abstract interface for the Inference Router. See docs/ARCHITECTURE.md Section 8."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import Protocol

from inference.models import (
    CompletionRequest,
    CompletionResponse,
    EmbedRequest,
    EmbedResponse,
    ModelGroup,
    ToolCallRequest,
    ToolCallResponse,
    TranscriptionRequest,
    TranscriptionResponse,
)


class ProviderWatch(Protocol):
    """Told when a provider leaves a call with no answer, and when it answers."""

    def cannot_answer(self, provider: str, why: str) -> None: ...

    def answers(self, provider: str) -> None: ...


class InferenceRouter(ABC):
    """Routes all LLM and audio calls across one or more providers.

    The router selects a model based on a priority signal (HIGH→reasoning,
    MEDIUM→fast_cheap, LOW→high_volume), applies per-model cooldowns on
    rate-limit or payment errors, and rebuilds the model registry on refresh.
    The concrete implementation (ModelDispatcher) fans out across multiple
    providers; callers see a single interface regardless of which provider
    handles each call.
    """

    @abstractmethod
    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        """Run one chat-completion call. Retries within the requested pool on
        rate limit; raises `AllModelsRateLimitedError` if every model is throttled."""

    @abstractmethod
    async def transcribe(self, request: TranscriptionRequest) -> TranscriptionResponse:
        """Run one audio-transcription call via the same provider."""

    @abstractmethod
    async def refresh_catalog(self) -> None:
        """Re-fetch the model list from the provider and rebuild pools.

        Persists the result to the cache file on success. On failure, the
        previously cached pools (or the hardcoded fallback) are retained.
        """

    @abstractmethod
    def models_by_capability(self) -> dict[str, ModelGroup]:
        """Snapshot of the current pool state. Powers the `inference models` CLI."""

    @abstractmethod
    async def complete_with_tools(
        self,
        request: ToolCallRequest,
        token_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> ToolCallResponse:
        """Function-calling completion.  The model either returns a tool call or
        a final text message.  When *token_callback* is provided, text tokens are
        forwarded to it as they stream in (task 4 streaming).
        """

    @abstractmethod
    async def embed(self, request: EmbedRequest) -> EmbedResponse:
        """Embed a batch of texts and return one float vector per input."""

    def embedding_model_id(self) -> str:
        """The model embeddings come from, or "" when it cannot be determined.

        Vector stores use this to detect a change of embedding model, which
        invalidates every vector they hold - similarity across two models is
        meaningless. See utils/vector_space.py.
        """
        return ""

    def embedding_state(self) -> tuple[str, str]:
        """Whether embeddings work now: ("ready", ""), ("loading", "") or ("unavailable", why).

        A router that cannot tell says ("unknown", ""), never "ready".
        """
        return "unknown", ""

    def provider_state(self, name: str) -> tuple[str, str]:
        """What trying provider *name* found: ("ready", ""), ("checking", ""), ("failing", why) or unknown."""
        del name
        return "unknown", ""

    def set_provider_watch(self, watch: ProviderWatch | None) -> None:
        """Set who is told that a provider cannot answer, and that it answers again. See `ProviderWatch`."""
        del watch

    def take_over(self, old: InferenceRouter) -> None:
        """Take the place of *old*, and report where it did."""
        del old

    async def check_providers(self) -> dict[str, str]:
        """Ask each provider a small question. Each one, with why only you can make it answer, or ""."""
        return {}

    def set_model_sink(self, sink: Callable[[str, str], Awaitable[None]] | None) -> None:
        """Set who is told (task_id, model_id) as each tool-call completion starts.

        A router that cannot tell ignores it. Startup calls this on whatever router it builds.
        Only `ModelDispatcher` had it, so a scripted router failed startup with AttributeError,
        and the live Telegram test waited out its ten minutes every night from 2026-10-29
        (issue #82, item 6).
        """
        del sink

    def get_context_window(self, model_id: str) -> int:
        """Return the published context window (in tokens) for model_id from the live registry."""
        return 128_000

    def health_summary(self) -> dict[str, int | bool]:
        """Return whether the router currently has at least one usable model."""
        models = {(model.provider, model.id) for pool in self.models_by_capability().values() for model in pool.models}
        return {"ready": bool(models), "models": len(models), "providers": len({p for p, _ in models})}
