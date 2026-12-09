"""Model capability taxonomy and per-model metadata used by ModelDispatcher."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from enum import StrEnum

from inference.constants import _FREE_MODEL_QUALITY, _QUALITY_LOG_MAX, _QUALITY_LOG_MIN

# Model ids are split on these characters to get comparable name tokens.
_ID_SEPARATORS = re.compile(r"[-_./: ]+")


def _family_matches(lower: str, tokens: set[str], families: tuple[str, ...]) -> bool:
    """True when any name in *families* identifies this model.

    A single-word family ("opus", "pro") must match a whole id token, so "pro"
    never fires on "prometheus". A family that contains a separator ("gpt-5",
    "claude-3") can never *be* a token - the id is split on those very
    characters - so it is matched as a substring of the id instead. Matching
    those by token silently made every such entry dead, which hid the whole
    gpt-5 family from the reasoning pool.
    """
    return any(family in lower if _ID_SEPARATORS.search(family) else family in tokens for family in families)


def quality_from_cost(cost_per_token: float) -> float:
    """Derive a 0–1 base_quality score from output token price.

    Log-scale normalisation spreads scores across the wide pricing range of
    available models (~$0.000001–$0.015/token).  Free models receive a fixed
    floor of _FREE_MODEL_QUALITY.  ModelDispatcher blends this score with a
    live per-model success-rate EMA when ranking candidates.
    """
    if cost_per_token <= 0:
        return _FREE_MODEL_QUALITY
    log_cost = math.log10(cost_per_token)
    normalised = (log_cost - _QUALITY_LOG_MIN) / (_QUALITY_LOG_MAX - _QUALITY_LOG_MIN)
    return max(0.0, min(normalised, 1.0))


class ModelCapability(StrEnum):
    COMPLETION = "completion"
    TOOL_CALLS = "tool_calls"
    EMBEDDING = "embedding"
    TRANSCRIPTION = "transcription"
    VISION = "vision"
    AUDIO = "audio"
    REASONING = "reasoning"
    SPEED = "speed"


def capabilities_from_model_id(model_id: str, provider_name: str = "") -> frozenset[ModelCapability]:
    """Infer capabilities from naming conventions in the model ID and provider context.

    Categorizes models into completion, tool calling, embeddings, transcription,
    vision/multimodal, deep reasoning, and high-speed tiers.
    """
    lower = model_id.lower()
    caps: set[ModelCapability] = set()

    if "whisper" in lower or "transcri" in lower:
        caps.add(ModelCapability.TRANSCRIPTION)
        caps.add(ModelCapability.AUDIO)
        return frozenset(caps)

    if "tts" in lower or "audio" in lower:
        caps.add(ModelCapability.AUDIO)
        return frozenset(caps)

    if "embed" in lower:
        caps.add(ModelCapability.EMBEDDING)
        return frozenset(caps)

    _NON_CHAT_PATTERNS = (
        "prompt-guard",
        "llama-guard",
        "safeguard",
        "orpheus",
        "-guard-",
        "imagen",
        "veo",
        "lyria",
        "robotics",
        "deep-research",
        "live-translate",
        ":batch",
        ":nitro",
    )
    if any(kw in lower for kw in _NON_CHAT_PATTERNS):
        return frozenset()

    tokens = set(_ID_SEPARATORS.split(lower))

    # Core completion and tool calling
    caps.add(ModelCapability.COMPLETION)
    caps.add(ModelCapability.TOOL_CALLS)

    # Multimodal / Vision
    alpha_variants = ["ox-alpha", "oxalpha", "0x-alpha", "0xalpha", "0x_alpha", "ox_alpha", "stealth"]
    vision_models = ("gemini", "gpt-4o", "gpt-4.1", "gpt-5", "claude-3", "sonnet", "opus", "haiku")
    if any(k in lower for k in ["vision", "-vl", "image", *alpha_variants]) or _family_matches(
        lower, tokens, vision_models
    ):
        caps.add(ModelCapability.VISION)

    # Deep Reasoning / Complex Coding. "codex" sits alongside "coder": the
    # gpt-*-codex models are OpenAI's coding line and belong in this pool.
    reasoning_tokens = (
        "sonnet",
        "opus",
        "gpt-5",
        "gpt-4o",
        "gpt-4.1",
        "pro",
        "r1",
        "coder",
        "codex",
        "70b",
        "405b",
        "120b",
    )
    reasoning_keywords = [
        "deepseek-r1",
        "deepseek-chat",
        "deepseek-v3",
        "qwen3-coder",
        "qwen-2.5-coder",
        "qwen3.6-27b",
        # Current strong open families. Without these the free tier had exactly one
        # reasoning-tagged model, so no real choice was ever made in the pool.
        "minimax-m",
        "glm-4.6",
        "glm-5",
        "kimi-k",
        "nemotron-3-ultra",
        "nemotron-3-super",
        "inkling",
        "laguna-s",
        "laguna-xs",
        *alpha_variants,
    ]
    is_reasoning = _family_matches(lower, tokens, reasoning_tokens) or any(k in lower for k in reasoning_keywords)
    is_mini_nano = (
        ("mini" in tokens and "gemini" not in tokens) or "nano" in tokens or "flash-lite" in lower or "guard" in lower
    )
    if is_reasoning and not is_mini_nano:
        caps.add(ModelCapability.REASONING)

    # High-Speed / Ultra-Fast TTFT
    is_speed = (
        any(t in tokens for t in ["flash", "haiku", "nano", "8b", "lite", "turbo"])
        or ("mini" in tokens and "gemini" not in tokens)
        or "compound-mini" in lower
        or (provider_name == "groq" and "70b" in tokens)
    )
    if is_speed and not any(t in tokens for t in ["guard", "embed", "whisper"]):
        caps.add(ModelCapability.SPEED)

    # Models without function/tool calling support
    if "compound" in lower or "allam" in lower or any(k in lower for k in alpha_variants):
        caps.discard(ModelCapability.TOOL_CALLS)

    return frozenset(caps)


@dataclass(frozen=True)
class ModelInfo:
    """Immutable descriptor for one model on one provider.

    base_quality is a 0–1 price-derived score.  ModelDispatcher blends it
    with a live in-memory success-rate EMA to produce effective_quality for
    candidate ranking.
    """

    model_id: str
    provider_name: str
    capabilities: frozenset[ModelCapability]
    context_window: int  # max tokens (input + output combined)
    cost_per_token: float  # USD per output token; 0.0 for free models
    base_quality: float  # 0.0–1.0 quality estimate
    # Max total request size (chars) this model accepts. None = unlimited.
    # Free-tier providers (e.g. Groq free) cap request size far below north's
    # system-prompt + context, so they 413 on normal prompts; marking a low cap
    # here lets the dispatcher route large prompts to models that accept them.
    max_payload_chars: int | None = None
    # False when cost_per_token is the provider's stand-in rather than a published
    # figure. A catalog that lists ids and nothing else still needs *some* number
    # for price-ranked pools, but routing must not present a guess as a fact: the
    # facts layer records an unknown price instead, and ranks the model by prior.
    price_known: bool = True
    # The most tokens this endpoint accepts, when the server sets it below what the
    # model supports. A local server loads a model with the context it was started
    # with: Qwen3.5-9B supports 262K, but a llama-server started with 32K rejects more.
    # The model's facts are joined across providers, so they cannot say this.
    context_limit: int | None = None

    @property
    def is_free(self) -> bool:
        return self.cost_per_token == 0.0

    def supports(self, capability: ModelCapability) -> bool:
        return capability in self.capabilities
