"""The memory gateway is the one door: each write goes through it and refreshes the profile once."""

from __future__ import annotations

from pathlib import Path

import pytest

from memory import ContextDocument, LocalMemoryGateway, SQLiteContextStore
from memory.episodic import EpisodicStore
from memory.facts import FactStore


async def _no_vectors(texts: list[str]) -> list[list[float]]:
    return [[] for _ in texts]


async def _dates(facts: list[tuple[str, str]]) -> dict[int, tuple[str | None, str | None]]:
    return {index: ("2026-05-26", "2026-08-14") for index, _ in enumerate(facts)}


@pytest.fixture
def facts(tmp_path: Path) -> FactStore:
    return FactStore(db_path=tmp_path / "facts.db", embed_fn=_no_vectors, dates_fn=_dates)


@pytest.fixture
def memory(tmp_path: Path, facts: FactStore) -> LocalMemoryGateway:
    return LocalMemoryGateway(
        SQLiteContextStore(tmp_path / "memory.db"), facts, EpisodicStore(db_path=tmp_path / "episodic.db")
    )


async def _profile(memory: LocalMemoryGateway) -> str:
    return await memory.read_document(ContextDocument.USER)


# --- facts -------------------------------------------------------------------


async def test_a_fact_written_through_the_door_is_in_the_profile(memory) -> None:
    """Fact learning used to leave user.md alone until the next restart."""
    assert await memory.add_fact("User prefers tea", "preferences") is True

    assert "User prefers tea" in await _profile(memory)


async def test_a_fact_keeps_its_provenance(memory) -> None:
    await memory.add_fact(
        "The user works at Acme.",
        about="current job",
        source_path="/home/sam/resume.pdf",
        evidence="Acme, 2024 - now",
        confirmed=False,
        dates_checked=False,
    )

    [fact] = await memory.list_facts("user")
    assert (fact["about"], fact["source_path"], fact["confirmed"]) == ("current job", "/home/sam/resume.pdf", 0)
    # Not dates_checked, so the one-time dating pass reads its dates.
    assert await memory.date_facts() == 1


async def test_a_fact_by_default_skips_the_dating_pass(memory) -> None:
    await memory.add_fact("User likes trains")

    assert await memory.date_facts() == 0


async def test_an_edit_and_a_forget_reach_the_profile(memory) -> None:
    await memory.add_fact("User is called Sam", "identity")
    await memory.add_fact("User's favourite food is ramen", about="favourite food")
    [food] = await memory.matching_facts("favourite food")

    assert await memory.update_fact(food["id"], "User's favourite food is pho") is True
    assert "pho" in await _profile(memory) and "ramen" not in await _profile(memory)

    assert await memory.forget_facts([food["id"]]) == ["User's favourite food is pho"]
    assert "pho" not in await _profile(memory)
    assert await memory.count_facts_in(["identity"]) == 1


async def test_a_deleted_fact_leaves_the_profile(memory) -> None:
    await memory.add_fact("User is called Sam", "identity")
    await memory.add_fact("User prefers tea", "preferences")
    [tea] = await memory.list_facts("preferences")

    assert await memory.delete_fact(tea["id"]) is True
    assert await memory.delete_fact(tea["id"]) is False
    assert "User prefers tea" not in await _profile(memory)


async def test_forgetting_the_last_fact_empties_the_profile(memory) -> None:
    """The rebuild skipped its write when nothing was left, so user.md kept the forgotten fact."""
    await memory.add_fact("User prefers tea", "preferences")
    [tea] = await memory.list_facts("preferences")

    await memory.forget_facts([tea["id"]])

    assert "User prefers tea" not in await _profile(memory)


async def test_upkeep_dates_and_moves_facts_then_refreshes(memory) -> None:
    await memory.add_fact("User wants a frontier-lab role.", "north_stars")
    await memory.add_fact("The internship runs May 26 through August 14", "schedule", dates_checked=False)

    await memory.maintain()

    assert "frontier-lab role" in await memory.read_document(ContextDocument.NORTH_STARS)
    assert [fact["category"] for fact in await memory.list_facts()] == ["schedule"]
    assert "## North stars (your goals)\nUser wants a frontier-lab role." in await _profile(memory)


# --- documents ---------------------------------------------------------------


async def test_document_writes_reach_the_profile(memory) -> None:
    await memory.write_document(ContextDocument.JUDGEMENT_RULES, "User avoids Friday deploys.")
    assert "User avoids Friday deploys." in await _profile(memory)

    await memory.append_document(ContextDocument.JUDGEMENT_RULES, "User reads every diff.")
    assert "User avoids Friday deploys.\nUser reads every diff." in await _profile(memory)

    await memory.add_fact("User is called Sam", "identity")  # the profile is not rewritten when it would be empty
    await memory.delete_document(ContextDocument.JUDGEMENT_RULES)
    assert await memory.read_document(ContextDocument.JUDGEMENT_RULES) == ""
    assert "Friday deploys" not in await _profile(memory)


# --- notes -------------------------------------------------------------------


async def test_notes_are_kept_and_read_through_the_door(memory) -> None:
    await memory.record_note("task_a", "engineering", "Fixed the parser", outcome="success")
    await memory.record_note("task_b", "engineering", "Could not reach the API", outcome="failed")

    assert [note["task_id"] for note in await memory.recent_notes(limit=10)] == ["task_b", "task_a"]
    assert [task for task, _, _ in await memory.successful_notes(frozenset({"engineering"}))] == ["task_a"]


# --- without stores ----------------------------------------------------------


async def test_without_a_fact_or_note_store_the_door_is_empty_not_broken(tmp_path: Path) -> None:
    memory = LocalMemoryGateway(SQLiteContextStore(tmp_path / "memory.db"))

    assert memory.keeps_facts is False
    assert await memory.add_fact("User prefers tea") is False
    assert await memory.list_facts() == [] and await memory.fact_abouts() == []
    assert await memory.forget_facts(["x"]) == [] and await memory.date_facts() == 0
    await memory.record_note("task_a", "general", "A note")
    assert await memory.recent_notes() == []
    await memory.maintain()
