"""A task is told how much north remembers, so it searches memory before the web.

Told "everything you know is in the context, that is your memory", north never called
search_memory once a task got only the core card: for the user's own health insurance
and semester it searched the web instead (memory quality test, 2026-12-05).
"""

from __future__ import annotations

from pathlib import Path

from memory import LocalMemoryGateway, SQLiteContextStore
from memory.episodic import EpisodicStore
from memory.facts import FactStore
from memory.models import MemoryContext

_SYSTEM_PROMPT = Path(__file__).parents[3] / "agents" / "north" / "prompts" / "system.md"


async def _no_vectors(texts: list[str]) -> list[list[float]]:
    return [[] for _ in texts]


async def test_recall_says_how_many_facts_and_notes_north_keeps(tmp_path: Path) -> None:
    facts = FactStore(db_path=tmp_path / "facts.db", embed_fn=_no_vectors)
    notes = EpisodicStore(db_path=tmp_path / "episodic.db")
    memory = LocalMemoryGateway(SQLiteContextStore(tmp_path / "memory.db"), facts, notes)
    await memory.add_fact("User studies at State University", "education")
    await memory.add_fact("User likes tea", "preferences")
    [tea] = await memory.list_facts("preferences")
    await memory.add_fact("User prefers coffee", "preferences", about="drink")
    await memory.forget_facts([tea["id"]])
    await memory.record_note("t1", "general", "Asked: hello")

    recalled = await memory.recall(await memory.principal_for("north", "general"), "anything")

    # The forgotten fact is not one a search can find.
    assert (recalled.facts_kept, recalled.notes_kept) == (2, 1)
    assert "north remembers 2 facts and 1 task notes" in recalled.render()
    assert "search_memory" in recalled.render()


def test_no_count_line_when_nothing_is_kept() -> None:
    assert "north remembers" not in MemoryContext(facts=["User likes tea"]).render()


def test_the_prompt_sends_north_to_its_memory_before_the_web() -> None:
    prompt = _SYSTEM_PROMPT.read_text(encoding="utf-8")

    assert "That is your memory." not in prompt
    assert "call `search_memory`" in prompt
    assert "Never search the web for facts about the user." in prompt
