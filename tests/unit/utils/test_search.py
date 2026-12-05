"""The shared search helpers: FTS5 queries, the word index, RRF and MMR."""

from __future__ import annotations

import sqlite3

import pytest

from utils.search import (
    RRF_K,
    all_words_query,
    any_word_query,
    best_first,
    build_word_index,
    diverse,
    reciprocal_rank_fusion,
)


def test_all_words_requires_each_word_and_splits_on_punctuation() -> None:
    assert all_words_query("weekly report") == '"weekly" AND "report"'
    assert all_words_query("Don't fizzbuzz(n)") == '"Don" AND "t" AND "fizzbuzz" AND "n"'
    assert all_words_query("remind", prefix=True) == '"remind"*'
    assert all_words_query("?!") == ""


def test_any_word_matches_one_word_and_leaves_out_stop_words() -> None:
    assert any_word_query("What is my school email?") == '"what" OR "school" OR "email"'
    assert any_word_query("Email EMAIL email") == '"email"'
    assert any_word_query("is it my") == ""


@pytest.fixture
def conn() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE notes (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
    connection.executemany(
        "INSERT INTO notes VALUES (?, ?)",
        [("both", "tea and coffee"), ("tea", "green tea"), ("valid", "unit validation of the checkpoints")],
    )
    build_word_index(connection, "notes", "body")
    return connection


def _match(conn: sqlite3.Connection, query: str) -> list[str]:
    rows = conn.execute(
        "SELECT n.id FROM notes_fts JOIN notes n ON n.rowid = notes_fts.rowid WHERE notes_fts MATCH ? "
        "ORDER BY notes_fts.rank, n.id",
        (query,),
    ).fetchall()
    return [row[0] for row in rows]


def test_any_word_finds_more_than_all_words_and_ranks_more_matches_first(conn: sqlite3.Connection) -> None:
    assert _match(conn, all_words_query("tea coffee")) == ["both"]
    assert _match(conn, any_word_query("tea coffee")) == ["both", "tea"]


def test_the_word_index_stems_and_covers_rows_written_before_it(conn: sqlite3.Connection) -> None:
    # The rows above were inserted before build_word_index: the rebuild indexed them.
    assert _match(conn, any_word_query("validate checkpointing")) == ["valid"]


def test_the_word_index_stays_in_step_with_the_table(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO notes VALUES ('new', 'oolong')")
    assert _match(conn, any_word_query("oolong")) == ["new"]
    conn.execute("UPDATE notes SET body = 'matcha' WHERE id = 'new'")
    assert _match(conn, any_word_query("oolong")) == []
    assert _match(conn, any_word_query("matcha")) == ["new"]
    conn.execute("DELETE FROM notes WHERE id = 'new'")
    assert _match(conn, any_word_query("matcha")) == []


def test_rrf_adds_one_over_k_plus_rank_and_rewards_agreement() -> None:
    scores = reciprocal_rank_fusion(["a", "b"], ["b", "c"])
    assert scores["a"] == pytest.approx(1 / (RRF_K + 1))
    assert scores["b"] == pytest.approx(1 / (RRF_K + 2) + 1 / (RRF_K + 1))
    # Second in both lists beats first in one.
    assert best_first(scores) == ["b", "a", "c"]
    assert reciprocal_rank_fusion([], []) == {}


def test_best_first_breaks_a_tie_by_id() -> None:
    assert best_first({"b": 1.0, "a": 1.0, "c": 2.0}) == ["c", "a", "b"]


def test_diverse_drops_a_near_copy_for_a_different_item() -> None:
    scores = {"first": 1.0, "copy": 0.97, "other": 0.8}
    vectors = {"first": [1.0, 0.0], "copy": [0.999, 0.04], "other": [0.6, 0.8]}

    assert diverse(scores, vectors, 2) == ["first", "other"]
    # Without vectors nothing looks alike, so it is relevance order.
    assert diverse(scores, {}, 2) == ["first", "copy"]
    assert diverse(scores, vectors, 5) == ["first", "other", "copy"]
