"""LiteLLM's price/context table as facts.

LiteLLM publishes one static JSON describing ~3,500 model entries across 40+
providers. It carries no quality scores, but it is the only source that
describes several models north most wants to use - the ``-codex`` line among
them - and it covers providers that publish nothing but a list of ids.
"""

from __future__ import annotations

from datetime import UTC, datetime

from inference.facts.identity import canonical
from inference.facts.models import ModelFacts, Rank, fact
from inference.facts.sources.daily import DailyCatalog

SOURCE = "litellm"
CATALOG_URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"

# Entries that are not chat/completion models. LiteLLM mixes image, audio,
# rerank and moderation models into the same file.
_CHAT_MODES = frozenset({"chat", "completion", "responses"})
# A spec template, not a model.
_SKIP_KEYS = frozenset({"sample_spec"})


def facts_from_catalog(raw: dict, when: datetime | None = None) -> list[ModelFacts]:
    """Parse the LiteLLM table into fact records, chat-capable entries only."""
    fetched_at = when or datetime.now(UTC)
    out: list[ModelFacts] = []
    for model_id, entry in raw.items():
        if model_id in _SKIP_KEYS or not isinstance(entry, dict):
            continue
        if str(entry.get("mode") or "") not in _CHAT_MODES:
            continue
        canonical_id = canonical(model_id)
        if not canonical_id:
            continue
        context_window = entry.get("max_input_tokens") or entry.get("max_tokens")
        max_output = entry.get("max_output_tokens")
        modalities = frozenset(str(m) for m in (entry.get("supported_modalities") or []))
        out.append(
            ModelFacts(
                canonical_id=canonical_id,
                # Only chat/completion modes reach here, so the entry existing is
                # itself the declaration.
                supports_completion=fact(True, Rank.DECLARED, SOURCE, fetched_at),
                context_window=(
                    fact(int(context_window), Rank.DECLARED, SOURCE, fetched_at) if context_window else None
                ),
                max_output_tokens=(fact(int(max_output), Rank.DECLARED, SOURCE, fetched_at) if max_output else None),
                supports_tools=fact(bool(entry.get("supports_function_calling")), Rank.DECLARED, SOURCE, fetched_at),
                supports_reasoning=fact(bool(entry.get("supports_reasoning")), Rank.DECLARED, SOURCE, fetched_at),
                supports_structured=fact(
                    bool(entry.get("supports_response_schema")), Rank.DECLARED, SOURCE, fetched_at
                ),
                input_modalities=(fact(modalities, Rank.DECLARED, SOURCE, fetched_at) if modalities else None),
            )
        )
    return out


class LiteLLMSource(DailyCatalog):
    """The LiteLLM table, fetched daily."""

    name = "LiteLLM"
    url = CATALOG_URL

    def parse(self, raw: dict, when: datetime) -> list[ModelFacts]:
        return facts_from_catalog(raw, when)
