"""A task gets the core card of the profile; the rest of memory is found by the search.

In 47 judged tasks the sections used were User, Judgement rules, Identity and North
stars; Education, Projects, Skills, Schedule, Health and Finances were used in none.
So recall sends the core card, and the other topics come through the search.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from memory import ContextDocument, LocalMemoryGateway, SQLiteContextStore
from memory.episodic import EpisodicStore
from memory.facts import FactStore
from memory.models import document_sections
from memory.profile import core_card

PROFILE = """# User Profile

## Identity
- The user is Sam.

## Preferences
- Sam likes short answers.

## User
- Sam moved to Oakland.

## North stars (your goals)
Ship the thesis.

## Judgement rules
Never send email without asking.

## Education
- Sam studies at State University.

## Health
- Sam is allergic to penicillin."""

CORE = ["User Profile", "Identity", "Preferences", "User", "North stars (your goals)", "Judgement rules"]


async def _no_vectors(texts: list[str]) -> list[list[float]]:
    return [[] for _ in texts]


@pytest.fixture
async def memory(tmp_path: Path) -> tuple[LocalMemoryGateway, SQLiteContextStore]:
    facts = FactStore(db_path=tmp_path / "facts.db", embed_fn=_no_vectors)
    documents = SQLiteContextStore(tmp_path / "memory.db")
    notes = EpisodicStore(db_path=tmp_path / "episodic.db")
    gateway = LocalMemoryGateway(documents, facts, notes)
    await gateway.add_fact("Sam studies at State University", "education")
    await gateway.add_fact("Sam likes short answers", "preferences")
    await gateway.record_note("t1", "general", "Asked: fix the thesis build. Did: pinned the LaTeX version.")
    return gateway, documents


def test_the_core_card_has_exactly_the_core_sections() -> None:
    card = core_card(PROFILE)

    assert [heading for heading, _ in document_sections(card)] == CORE
    assert "Never send email without asking." in card and "Ship the thesis." in card
    assert "State University" not in card and "penicillin" not in card


def test_a_profile_without_a_core_section_gives_no_card() -> None:
    assert core_card("") == ""
    assert core_card("# User Profile\n\n## Health\n- Sam is allergic to penicillin.") == ""


async def test_recall_sends_the_core_card_and_keeps_the_full_profile(memory) -> None:
    gateway, documents = memory
    await documents.write(ContextDocument.USER, PROFILE)

    recalled = await gateway.recall(await gateway.principal_for("north", "general"), "hello")

    assert recalled.documents == [core_card(PROFILE)]
    assert await gateway.read_document(ContextDocument.USER) == PROFILE  # the Memory page shows it all
    # The memory-use judge still sees one item per section.
    profile_items = [item.id for item in recalled.items() if item.kind == "profile"]
    assert profile_items == [f"profile:{heading}" for heading in CORE]


async def test_a_fact_from_another_topic_reaches_recall_through_the_search(memory) -> None:
    gateway, _ = memory
    # The rebuilt profile shows the education fact, but outside the core card.
    assert "State University" in await gateway.read_document(ContextDocument.USER)

    recalled = await gateway.recall(await gateway.principal_for("north", "general"), "which university")

    assert "State University" not in "\n".join(recalled.documents)
    assert any("State University" in fact for fact in recalled.facts)


async def test_a_topic_scoped_principal_gets_no_profile(memory) -> None:
    gateway, _ = memory

    recalled = await gateway.recall(await gateway.principal_for("coder", "engineering"), "short answers")

    assert recalled.documents == []
    assert any("short answers" in fact for fact in recalled.facts)


async def test_the_door_search_returns_facts_and_notes_without_the_card(memory) -> None:
    gateway, _ = memory
    principal = await gateway.principal_for("north", "general")

    found = await gateway.search(principal, "thesis State University")

    assert found.documents == []
    assert any("State University" in fact for fact in found.facts)
    assert any("LaTeX" in note for note in found.episodes)
    assert len(found.fact_ids) == len(found.facts) and len(found.episode_ids) == len(found.episodes)
    # A fact the card shows is still found: the search answers what was asked.
    assert any("short answers" in fact for fact in (await gateway.search(principal, "short answers")).facts)
