"""Your profile: the readable summary of your facts and your documents; tasks get its core card.

One home for each thing North knows. Facts about you live in the fact store; your
judgement rules and north stars live in their documents, which you edit on the
Memory page and which the approval decider and the goal check read. The profile
(user.md) is a view of both, rewritten whenever either changes, so nothing is
kept twice and an edit in one place cannot leave a stale copy in another.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from memory.dedup import normalize_for_dedup
from memory.models import ContextDocument, document_sections

if TYPE_CHECKING:
    from memory.base import ContextStore
    from memory.facts import FactStore

logger = logging.getLogger(__name__)

# Identity first: a profile is read top-down, and who someone is comes before
# what they are working on. "user" holds what the user stated in conversation.
#
# The order is also what survives the 12,000-character cap in memory/gateway.py:
# the cap cuts the end. In 120 replayed tasks (experiments/memory_recall) the
# judgement rules were used in 58 and the goals in 31, but they came last and the
# cap cut the rules; health, finances and other were used in 1 task each. So the
# core topics and the two documents come first, and the rarely used topics last.
PROFILE_TOPIC_ORDER = [
    "identity",
    "preferences",
    "user",
    "jobs",
    "education",
    "projects",
    "skills",
    "schedule",
    "health",
    "finances",
    "other",
]
_ALWAYS_FULL = frozenset({"identity", "preferences"})
# Topics placed before the goal and rule documents.
_CORE_TOPICS = _ALWAYS_FULL | {"user"}

# The documents the profile shows as written, after the facts.
_DOCUMENT_SECTIONS = (
    (ContextDocument.NORTH_STARS, "North stars (your goals)"),
    (ContextDocument.JUDGEMENT_RULES, "Judgement rules"),
)
# Fact categories that used to hold copies of those documents.
_COPIED_INTO_FACTS = {
    "north_stars": ContextDocument.NORTH_STARS,
    "judgement_rules": ContextDocument.JUDGEMENT_RULES,
}


async def rebuild_profile(fact_store: FactStore | None, context_store: ContextStore) -> None:
    """Rewrite user.md from your facts and your goal and rule documents. Never raises."""
    if fact_store is None:
        return  # without facts this would overwrite the profile with only the documents
    try:
        profile = await fact_store.render_profile(topic_order=PROFILE_TOPIC_ORDER, always_full=_ALWAYS_FULL)
        sections = []
        for document, title in _DOCUMENT_SECTIONS:
            text = (await context_store.read(document)).strip()
            if text:
                sections.append(f"## {title}\n{text}")
        # Written even when empty: with the last fact forgotten, skipping the write kept showing it.
        text = "\n\n".join(_core_first(profile, sections)) if profile or sections else ""
        await context_store.write(ContextDocument.USER, text)
    except Exception:
        logger.warning("Could not rebuild the user profile document", exc_info=True)


def core_card(profile: str) -> str:
    """The part of the profile every task gets: the title, the core topics, and the goal and rule documents.

    The other topics are found by the search when a task names them. In 47 judged
    tasks, User, Judgement rules, Identity and North stars were the sections used;
    Education, Projects, Skills, Schedule, Health and Finances were used in none.
    Empty when the profile has no core section, so a bare title is not sent.
    """
    core = _CORE_TOPICS | {title.lower() for _, title in _DOCUMENT_SECTIONS}
    kept = [text for heading, text in document_sections(profile) if _is_core(heading, text, core)]
    if all(text.startswith("# ") and "\n" not in text for text in kept):
        return ""
    return "\n\n".join(kept)


def _is_core(heading: str, text: str, core: frozenset[str] | set[str]) -> bool:
    """True for the title or text before the first topic, and for a section whose heading is in *core*."""
    return not text.startswith("## ") or heading.lower() in core


def _core_first(profile: str, documents: list[str]) -> list[str]:
    """The title and core topics, then the goal and rule documents, then the other topics."""
    head, rest = [], []
    for heading, text in document_sections(profile) if profile else []:
        (head if _is_core(heading, text, _CORE_TOPICS) else rest).append(text)
    return [*(head or ["# User Profile"]), *documents, *rest]


async def move_rule_and_goal_facts(fact_store: FactStore, context_store: ContextStore) -> int:
    """Move judgement-rule and north-star facts into their documents, once; return how many.

    Extraction used to write each rule and goal twice: into its document, which
    the decider, the goal check and the Documents tab read, and into the fact
    store, which the profile and recall read. Editing the document changed one
    copy. Anything only the fact store held is added to the document first, so
    nothing is lost; a fact that has ended or was replaced is not brought back.
    """
    moved = 0
    for category, document in _COPIED_INTO_FACTS.items():
        facts = await fact_store.all_facts(category)
        if not facts:
            continue
        existing = await context_store.read(document)
        known = {normalize_for_dedup(line) for line in existing.splitlines() if line.strip()}
        missing = [
            fact["content"]
            for fact in facts
            if fact["status"] == "active" and not fact["ended"] and normalize_for_dedup(fact["content"]) not in known
        ]
        if missing:
            await context_store.write(document, "\n".join([existing.rstrip(), *missing]).strip() + "\n")
        for fact in facts:
            await fact_store.delete_fact(fact["id"])
        moved += len(facts)
    if moved:
        logger.info("Moved %d judgement-rule and north-star fact(s) into their documents", moved)
    return moved
