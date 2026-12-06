"""Fact recall: meaning and words merged by rank, a meaning floor, a fixed number, a word index in step."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from memory import facts as facts_module
from memory.facts import FactStore

QUERY = [1.0, 0.0]
# Cosine 0.55 with QUERY: below the meaning floor, as small talk is against every fact.
FAR = [0.55, 0.835]
# Cosine 0.70 with QUERY: above it.
NEAR = [0.7, 0.714]


def _embedder(vectors: dict[str, list[float]], default: list[float]):
    async def embed(texts: list[str]) -> list[list[float]]:
        return [vectors.get(text, default) for text in texts]

    return embed


def _bare(found: list[str]) -> list[str]:
    return [text.split(" (")[0] for text in found]


async def test_a_greeting_gets_no_facts_but_a_shared_word_still_finds_one(tmp_path: Path) -> None:
    store = FactStore(tmp_path / "facts.db", _embedder({"hey": QUERY, "hey, my dentist?": QUERY}, FAR))
    for i in range(12):
        await store.add_fact(f"User fact number {i}", category=f"topic{i}")
    await store.add_fact("User's dentist is Dr. Lee", category="health")

    assert await store.search("hey") == []
    assert _bare(await store.search("hey, my dentist?")) == ["User's dentist is Dr. Lee"]


async def test_recall_returns_a_fixed_number_of_facts(tmp_path: Path) -> None:
    store = FactStore(tmp_path / "facts.db", _embedder({"q": QUERY}, NEAR))
    for i in range(12):
        await store.add_fact(f"User fact number {i}", category=f"topic{i}")

    assert len(await store.search("q")) == facts_module._FACT_LIMIT == 10
    assert len(await store.search("q", max_results=3)) == 3


async def test_topic_scoping_holds_for_both_rankings(tmp_path: Path) -> None:
    store = FactStore(tmp_path / "facts.db", _embedder({"q tea": QUERY}, NEAR))
    await store.add_fact("User drinks tea", category="preferences")
    await store.add_fact("User's tea budget is $20", category="finances")

    found = await store.search_with_ids("q tea", allowed_categories=frozenset({"preferences"}))

    assert _bare([text for _, text in found]) == ["User drinks tea"]
    assert await store.search_with_ids("q tea", allowed_categories=frozenset()) == []


async def test_the_word_index_follows_insert_update_supersede_forget_and_delete(tmp_path: Path) -> None:
    async def down(texts: list[str]) -> list[list[float]]:
        raise RuntimeError("embedder down")

    store = FactStore(tmp_path / "facts.db", down)  # recall by words alone
    await store.add_fact("User drinks oolong", category="preferences")
    assert _bare(await store.search("oolong")) == ["User drinks oolong"]

    (fact,) = await store.all_facts()
    await store.update_fact(fact["id"], "User drinks matcha")
    assert await store.search("oolong") == []
    assert _bare(await store.search("matcha")) == ["User drinks matcha"]

    await store.add_fact("User lives in Austin", category="identity", about="home city")
    await store.add_fact("User lives in Denver", category="identity", about="home city")
    assert _bare(await store.search("lives")) == ["User lives in Denver"]  # Austin is superseded

    denver = next(f["id"] for f in await store.all_facts() if f["content"] == "User lives in Denver")
    await store.forget([denver])
    assert await store.search("lives") == []

    matcha = next(f["id"] for f in await store.all_facts() if f["content"] == "User drinks matcha")
    await store.delete_fact(matcha)
    assert await store.search("matcha") == []


async def test_facts_stored_before_the_word_index_are_found_by_their_words(tmp_path: Path) -> None:
    db = tmp_path / "facts.db"
    with sqlite3.connect(db) as conn:
        conn.executescript(facts_module._SCHEMA)
        conn.execute(
            "INSERT INTO context_facts (id, content, category, updated_at) "
            "VALUES ('f1', 'User likes jazz', 'user', 'x')"
        )

    store = FactStore(db, _embedder({}, []))

    assert await store.search_with_ids("jazz") == [("f1", "User likes jazz")]
