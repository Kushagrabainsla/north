"""Task-note recall: words and meaning merged by rank, a newer note first on a tie, no near copies, a day on each."""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

import utils.time as north_time
from memory.episodic import EpisodicStore, _label
from utils.time import localnow

QUERY = [1.0, 0.0, 0.0]
_DAY = re.compile(r"^[A-Z][a-z]{2} \d{1,2}(, \d{4})?: ")


async def _found(store: EpisodicStore, query: str, max_results: int = 3) -> list[str]:
    """The recalled notes without the day each one starts with."""
    return [_DAY.sub("", note) for note in await store.search(query, max_results=max_results)]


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

    assert await _found(store, "kasa panel", max_results=2) == [first, other]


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

    assert await _found(store, "fix the build", max_results=2) == [new, old]


async def test_without_an_embedder_the_words_alone_find_a_note(tmp_path: Path) -> None:
    store = EpisodicStore(tmp_path / "episodic.db")
    await store.record("t1", "general", "Set a noon reminder to drink water.")
    await store.record("t2", "general", "Summarized the arXiv feed.")

    today = localnow()
    assert await store.search("what was that noon reminder") == [
        f"{today:%b} {today.day}: Set a noon reminder to drink water."
    ]
    assert await store.search("unrelated words") == []


def test_a_note_starts_with_its_day_in_the_settings_zone_then_its_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    """A note from October read like one from today; 20:00 UTC on Dec 4 is Dec 5 in India."""
    monkeypatch.setattr(north_time, "_configured_timezone_name", None)
    written = "2026-12-04T20:00:00+00:00"
    today = date(2026, 12, 5)

    north_time.configure_timezone("America/Los_Angeles")
    assert (
        _label("Asked: sync the Kasa lights.", "failed", written, today)
        == "Dec 4: [FAILED] Asked: sync the Kasa lights."
    )
    north_time.configure_timezone("Asia/Kolkata")
    assert (
        _label("Asked: sync the Kasa lights.", "failed", written, today)
        == "Dec 5: [FAILED] Asked: sync the Kasa lights."
    )
    assert _label("did half of it", "partial", written, today) == "Dec 5: [PARTIAL] did half of it"
    assert _label("did all of it", "success", written, today) == "Dec 5: did all of it"


def test_a_note_shows_its_year_only_when_it_is_from_another_year(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(north_time, "_configured_timezone_name", None)
    north_time.configure_timezone("America/Los_Angeles")

    assert (
        _label("old run", "cancelled", "2025-12-04T20:00:00+00:00", date(2026, 1, 2))
        == "Dec 4, 2025: [CANCELLED] old run"
    )
    assert _label("new run", "success", "2026-01-01T20:00:00+00:00", date(2026, 1, 2)) == "Jan 1: new run"
    assert _label("no time", "success", "not a time", date(2026, 1, 2)) == "no time"
