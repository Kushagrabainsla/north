"""Models and enums for the Inference Router. See README Section 8."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel, Field

# The callables a store is handed instead of a router: a store owns storage, not
# inference. Each is wired in config/dependencies.py.
EmbedFn = Callable[[list[str]], Awaitable[list[list[float]]]]
# Given one new fact and the existing facts closest to it, return the indices of
# those the new fact makes untrue.
SupersedeFn = Callable[[str, list[str]], Awaitable[list[int]]]
# Given short names and the facts that mention them, say what each one means.
GlossaryFn = Callable[[dict[str, list[str]]], Awaitable[dict[str, str]]]
# Given facts and the day each was learned, return the dates each one states it is
# true from and until (YYYY-MM-DD or None), keyed by the fact's index.
DatesFn = Callable[[list[tuple[str, str]]], Awaitable[dict[int, tuple[str | None, str | None]]]]


class ModelEntry(BaseModel):
    """One model, with the provider that serves it."""

    id: str
    provider: str


class ModelGroup(BaseModel):
    """The models that can do one thing (reasoning, vision, embeddings), for display. Routing does not read it."""

    name: str
    models: list[ModelEntry]


class CompletionRequest(BaseModel):
    """Input to a chat-completion call."""

    prompt: str
    component: str
    task_id: str | None = None
    run_id: str | None = None
    # Names the prompt-cache session for a call that has no run, so calls sharing
    # a long fixed prefix reuse it: the planner's 6k-token prompt was 0-4% cached,
    # 95% with one key for every planner call. A run's own id takes precedence.
    cache_key: str | None = None
    max_tokens: int | None = None
    temperature: float | None = None
    # When True the provider is instructed to return valid JSON (response_format
    # json_object).  Only set this when the system prompt guarantees JSON output.
    json_mode: bool = False
    # Optional JSON Schema for structured output (response_format json_schema).
    # Takes precedence over json_mode and enforces the schema at the provider
    # level. Either an OpenAI wrapper - {"name": ..., "schema": {...}, "strict":
    # true} - or a bare JSON Schema, which is wrapped for you by
    # ``structured_schema()``. Read it through that property, never directly.
    response_schema: dict | None = None
    # False asks the model not to think before it answers, as far as the model allows: for a short answer that
    # follows rules, such as an approval. None leaves the model's own default. Haiku 5.5 thinks by default: about
    # 530 of the 646 output tokens of each approval were thinking, 2.7 s of 3.5 s (2026-11-23).
    thinking: bool | None = None
    # Model ids to keep out of candidate selection for this call. Used to force an
    # independent second opinion (e.g. a reviewer must not reuse the coder's model).
    # The dispatcher degrades gracefully if excluding would leave no candidates.
    exclude_models: list[str] = Field(default_factory=list)
    # Multimodal image input support: list of (base64_string, mime_type)
    images: list[tuple[str, str]] = Field(default_factory=list)

    @property
    def wants_json(self) -> bool:
        """True when this call asked for JSON, by either mechanism.

        The two ways of asking are a single question, so every check of "did the
        caller want JSON?" reads this rather than testing one flag and silently
        ignoring the other.
        """
        return self.json_mode or self.response_schema is not None

    @property
    def structured_schema(self) -> dict | None:
        """The response schema in the wrapper providers expect, or None.

        A bare JSON Schema (what ``Model.model_json_schema()`` returns) is not
        what the OpenAI-compatible ``json_schema`` response format takes - it
        wants the schema nested under a ``schema`` key. Callers get that wrong,
        and a malformed schema is rejected with a 400 that reads like an
        unrelated provider error, so the normalising happens here rather than at
        each call site.
        """
        raw = self.response_schema
        if raw is None:
            return None
        if isinstance(raw.get("schema"), dict):
            return raw
        body = {key: value for key, value in raw.items() if key not in ("name", "strict")}
        return {
            "name": raw.get("name") or "response",
            "schema": body,
            "strict": bool(raw.get("strict", False)),
        }

    def matches_schema(self, parsed: Any) -> bool:
        """True when *parsed* looks like the answer this request's schema asked for.

        A model that ignores the schema and narrates its reasoning usually still
        has some balanced ``{...}`` span buried in the prose. That span parses
        happily and carries none of the requested fields, so "is it JSON?" cannot
        tell a real answer from a stray one - the schema's own field names can.

        Judged on names only, never on types or values: the point is to catch a
        response that is not an answer at all, not to re-implement validation
        that the provider already enforces when it honours the schema.
        """
        wrapper = self.structured_schema
        if wrapper is None:
            return True
        body = wrapper["schema"]
        required = body.get("required")
        if isinstance(required, list) and required:
            return isinstance(parsed, dict) and set(required) <= parsed.keys()
        # No required fields declared (Pydantic omits them when every field has a
        # default). Fall back to the declared property names: a real answer has at
        # least one of them, a stray object from prose almost never does.
        properties = body.get("properties")
        if not isinstance(properties, dict) or not properties:
            return True
        return isinstance(parsed, dict) and bool(properties.keys() & parsed.keys())


class CompletionResponse(BaseModel):
    """Output of a chat-completion call. The Orchestrator logs this to the Ledger."""

    text: str
    model_used: str
    tokens_in: int
    tokens_out: int
    cost_usd: float
    # False when north has no price for the model: cost_usd is then 0.0 and
    # means "not known", and the ledger records the call as unpriced.
    priced: bool = True
    # Prompt tokens the provider served from its cache, and wrote to it. Both 0
    # when the provider reports nothing about caching - see inference/usage.py.
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning: str | None = None
    provider_metadata: dict[str, Any] = Field(default_factory=dict)


class ToolCallRequest(BaseModel):
    """Input to a function-calling completion.

    ``messages`` is the full OpenAI-format conversation history.
    ``tools`` is the list of OpenAI-format function definitions to offer.
    """

    messages: list[dict]
    tools: list[dict]
    component: str
    task_id: str | None = None
    run_id: str | None = None
    # See CompletionRequest.exclude_models - forces an independent model choice.
    exclude_models: list[str] = Field(default_factory=list)
    # How many user messages at the end of `messages` are new text on every call, such as the newest view of a
    # page. A provider that marks what to cache ends the cached part before them: a cache entry that holds one
    # can never be read again.
    uncached_tail: int = 0


class ToolCall(BaseModel):
    """One function invocation from a model response."""

    name: str
    call_id: str
    params: dict[str, Any] = Field(default_factory=dict)


class ToolCallResponse(BaseModel):
    """Result of a single function-calling turn.

    ``type`` is ``"tool_calls"`` when the model invoked one or more functions,
    or ``"message"`` when it produced a final text answer.
    ``calls`` carries every tool the model dispatched in this turn (often one,
    but models can and do issue multiple calls in parallel).
    """

    type: str  # "tool_calls" | "message"
    content: str | None = None
    calls: list[ToolCall] = []
    model_used: str
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    # See CompletionResponse.priced.
    priced: bool = True
    # Prompt tokens the provider served from its cache, and wrote to it. Both 0
    # when the provider reports nothing about caching - see inference/usage.py.
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning: str | None = None
    provider_metadata: dict[str, Any] = Field(default_factory=dict)


class TranscriptionRequest(BaseModel):
    """Input to an audio-transcription call. See README 8.6 and 16.6."""

    # Pydantic v2 supports `bytes` directly. Callers pass raw audio.
    audio: bytes
    model: str | None = None  # None → router uses its configured default
    component: str = "perception"
    task_id: str | None = None


class TranscriptionResponse(BaseModel):
    text: str
    model_used: str
    cost_usd: float = 0.0


class EmbedRequest(BaseModel):
    texts: list[str]
    component: str = "embed"
    task_id: str | None = None


class EmbedResponse(BaseModel):
    embeddings: list[list[float]]
    model_used: str
    cost_usd: float = 0.0


class InferenceRecord(BaseModel):
    """One inference call. Written to the Ledger with source=inference_router."""

    component: str
    model_used: str
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float
    cached_tokens: int = 0
    task_id: str | None = None


class CostSummary(BaseModel):
    """Aggregated inference costs over a window. Returned by the `costs` CLI command."""

    period: str
    total_cost_usd: float
    # Calls to a model north has no price for, left out of the total.
    unpriced_calls: int = 0
    by_component: dict[str, float] = Field(default_factory=dict)
    by_model: dict[str, float] = Field(default_factory=dict)
