"""Inference module constants."""

from __future__ import annotations

# Provider base URLs
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
GROQ_BASE_URL = "https://api.groq.com/openai/v1"
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
OPENCODE_ZEN_BASE_URL = "https://opencode.ai/zen/v1"
MISTRAL_BASE_URL = "https://api.mistral.ai/v1"

# HTTP timeouts
DEFAULT_TIMEOUT_SECONDS = 60.0
SSE_CHUNK_TIMEOUT_SECONDS = 30.0  # max seconds between SSE chunks before declaring a stall
# A server on this computer sends nothing while it loads a model or reads the prompt.
# On a 16 GB laptop a 27B model reads about 50 tokens a second, so a 50K-token prompt
# takes about 17 minutes before the first token.
LOCAL_WAIT_SECONDS = 1800.0
# The context Ollama gives a model on a computer with less than 24 GiB of GPU memory,
# unless OLLAMA_CONTEXT_LENGTH is set (docs.ollama.com/context-length). Ollama reports
# the real value only once the model is loaded, and its /v1 API cuts a longer prompt
# without an error, so north assumes the default until then.
OLLAMA_DEFAULT_CONTEXT = 4096

# Price-based quality normalisation for base_quality.
_QUALITY_LOG_MIN = -6.0  # log10 of ~$0.000001/token floor
_QUALITY_LOG_MAX = -1.82  # log10 of ~$0.015/token ceiling (frontier model)
_FREE_MODEL_QUALITY = 0.35  # floor for free-tier models (cost_per_token == 0)

# Tier thresholds used by ModelDispatcher.models_by_capability() (display only).
_QUALITY_TIER_HIGH: float = 0.70
_QUALITY_TIER_MEDIUM: float = 0.40

# Per-model EMA confidence blended with base_quality for candidate ranking.
_DEFAULT_MODEL_CONFIDENCE: float = 0.5
_MODEL_CONFIDENCE_ALPHA: float = 0.15
_MODEL_CONFIDENCE_MAX_WEIGHT: float = 0.30
_MODEL_CONFIDENCE_FULL_USES: int = 20

# Preferred-model promotion (see inference/model_policy.py). A curated model is
# only promoted ahead of the price-ranked catalog while it is healthy: once it
# has been tried at least _PREFERRED_MIN_USES times and its success EMA has
# fallen below _PREFERRED_HEALTH_FLOOR, it drops back to its normal price
# position instead of being retried first on every call (so a persistently
# failing preference cannot pin latency/errors to the front of the queue).
_PREFERRED_MIN_USES: int = 5
_PREFERRED_HEALTH_FLOOR: float = 0.35

# Observed speed, in output tokens per second, measured per (model, provider) on
# this install. Routing ranked on quality and price alone, with no term for how
# long a model actually takes - so two free models averaging over two minutes per
# agent run kept winning on price, and nothing could notice. A model measured
# below the floor is pushed to the tail of its chain: still reachable when it is
# the only thing that qualifies, never preferred while something quicker fits.
#
# The floor is deliberately low. It is there to catch models that are unusable
# for interactive work, not to shave seconds: at 4 tok/s a 700-token answer takes
# three minutes, which is the behaviour actually observed.
_MODEL_SPEED_ALPHA: float = 0.25
_MODEL_SPEED_MIN_SAMPLES: int = 3
_MODEL_SPEED_FLOOR_TOK_PER_SEC: float = 5.0

# (task_id, component, capability, priority) is reused for that task's later
# steps so a multi-step coding task is done by one consistent model. Bounded
# LRU so a long-lived server never grows this map without limit.
_STICKY_MAX_ENTRIES: int = 512
