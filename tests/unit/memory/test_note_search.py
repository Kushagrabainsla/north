"""Task-note recall: words and meaning merged by rank, a newer note first on a tie, no near copies."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from memory.episodic import EpisodicStore

QUERY = [1.0, 0.0, 0.0]


def _embedder(vectors: dict[str, list[float]]):
    async def embed(texts: list[str]) -> list[list[float]]:
        return [vectors[text] for text in texts]

    return embed


async def test_a_near_copy_gives_its_place_to_a_different_note(tmp_path: Path) -> None:
    first, copy, other = (
        "Asked: add a Kasa panel with switches.",
        "Asked: add a Kasa panel with sliders.",
        "Asked: make the Kasa music sync work. Did: it failed.",
    )
    vectors = {
        "kasa panel": QUERY,
        first: [0.9, 0.436, 0.0],
        copy: [0.89, 0.456, 0.0],  # 0.9998 with the first: a near copy
        other: [0.75, -0.3, 0.589],  # 0.54 with the first
    }
    store = EpisodicStore(tmp_path / "episodic.db", _embedder(vectors))
    for task, summary in (("t1", first), ("t2", copy), ("t3", other)):
        await store.record(task, "general", summary)

    assert await store.search("kasa panel", max_results=2) == [first, other]


@pytest.mark.parametrize("older_first", [True, False])
async def test_a_newer_note_wins_a_tie(tmp_path: Path, older_first: bool) -> None:
    old, new = "Fixed the build, try old.", "Fixed the build, try new."
    db = tmp_path / "episodic.db"
    store = EpisodicStore(db, _embedder({"fix the build": QUERY, old: QUERY, new: QUERY}))
    for task, summary in (("t-old", old), ("t-new", new)) if older_first else (("t-new", new), ("t-old", old)):
        await store.record(task, "general", summary)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE episodes SET timestamp = ? WHERE task_id = 't-old'",
            ((datetime.now(UTC) - timedelta(days=90)).isoformat(),),
        )

    assert await store.search("fix the build", max_results=2) == [new, old]


async def test_without_an_embedder_the_words_alone_find_a_note(tmp_path: Path) -> None:
    store = EpisodicStore(tmp_path / "episodic.db")
    await store.record("t1", "general", "Set a noon reminder to drink water.")
    await store.record("t2", "general", "Summarized the arXiv feed.")

    assert await store.search("what was that noon reminder") == ["Set a noon reminder to drink water."]
    assert await store.search("unrelated words") == []
