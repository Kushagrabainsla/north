"""One search for north: by meaning and by words, merged by rank.

Facts, task notes, tools and the ledger's search box use these helpers. A store
keeps an SQLite FTS5 index (its word index) beside its table, ranks by words and
by embedding similarity, and merges the two lists with reciprocal rank fusion
(RRF). Mem0, Graphiti and Anthropic's contextual retrieval merge the same way:
an embedding misses an exact name or number ("115BAC", "PACER"), and words miss
a paraphrase, so each list finds what the other drops.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Mapping, Sequence

from utils.math import cosine_similarity
from utils.text import STOPWORDS

# A word as FTS5's unicode61 tokenizer reads one: a run of letters and digits. `_` splits too.
_WORD = re.compile(r"[^\W_]+")

# The constant of Cormack et al. (2009). It keeps the top of one list from
# outweighing a candidate that both lists rank well.
RRF_K = 60

# Porter stemming, so "validate" finds "validation" and "checkpointing" finds
# "checkpoint". The ledger's search box keeps the plain tokenizer: it matches
# what the user types as a prefix, and a stem is not a prefix of the word.
_RECALL_TOKENIZER = "porter unicode61"

# Maximal marginal relevance (Carbonell and Goldstein, 1998): 0.7 of the choice
# is relevance and 0.3 is "not like what is already chosen".
MMR_LAMBDA = 0.7


def all_words_query(query: str, *, prefix: bool = False) -> str:
    """*query* as an FTS5 match: each word quoted, all required; "" when it has no word.

    With *prefix*, a word also matches the words it starts: a search box gets "remind" for "reminder".
    Words are split as the index splits them, on anything but letters and digits. Deleting punctuation
    instead turned "Don't" into "Dont" and "fizzbuzz(n)" into "fizzbuzzn", which no entry holds: 10 of
    50 older tasks could not be found by the first words of their own prompt.
    """
    star = "*" if prefix else ""
    return " AND ".join(f'"{word}"{star}' for word in _WORD.findall(query))


def any_word_query(query: str) -> str:
    """*query* as an FTS5 match for recall: any one of its words, stop words left out; "" when none is left.

    A recall question is a sentence, and the item that answers it seldom holds
    every word of it. FTS5's bm25 then ranks the items that hold more and rarer
    words first. Stop words ("my", "the") are in nearly every item, so they
    would make every item a match.
    """
    words = dict.fromkeys(w.lower() for w in _WORD.findall(query) if w.lower() not in STOPWORDS)
    return " OR ".join(f'"{word}"' for word in words)


def build_word_index(conn: sqlite3.Connection, table: str, column: str) -> None:
    """Create `<table>_fts` over *table*.*column*, with triggers that keep it in step, and rebuild it.

    The index reads its text from the table (external content), so it holds no
    second copy. Rebuilt on each start: a table of a few thousand rows takes
    milliseconds, and the rebuild also adds rows written before the index
    existed. Raises sqlite3.OperationalError when SQLite has no FTS5.
    """
    fts = f"{table}_fts"
    conn.execute(
        f"CREATE VIRTUAL TABLE IF NOT EXISTS {fts} USING fts5("
        f"{column}, content='{table}', content_rowid='rowid', tokenize='{_RECALL_TOKENIZER}')"
    )
    conn.execute(
        f"CREATE TRIGGER IF NOT EXISTS {fts}_insert AFTER INSERT ON {table} BEGIN "
        f"INSERT INTO {fts}(rowid, {column}) VALUES (new.rowid, new.{column}); END"
    )
    conn.execute(
        f"CREATE TRIGGER IF NOT EXISTS {fts}_delete AFTER DELETE ON {table} BEGIN "
        f"INSERT INTO {fts}({fts}, rowid, {column}) VALUES ('delete', old.rowid, old.{column}); END"
    )
    conn.execute(
        f"CREATE TRIGGER IF NOT EXISTS {fts}_update AFTER UPDATE OF {column} ON {table} BEGIN "
        f"INSERT INTO {fts}({fts}, rowid, {column}) VALUES ('delete', old.rowid, old.{column}); "
        f"INSERT INTO {fts}(rowid, {column}) VALUES (new.rowid, new.{column}); END"
    )
    conn.execute(f"INSERT INTO {fts}({fts}) VALUES ('rebuild')")


def reciprocal_rank_fusion(*rankings: Sequence[str]) -> dict[str, float]:
    """Each id's RRF score: the sum, over the rankings that hold it, of 1 / (RRF_K + its rank).

    Ranks, not scores, are added, so a cosine and a bm25 value never have to be
    put on one scale.
    """
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (RRF_K + rank)
    return scores


def best_first(scores: Mapping[str, float]) -> list[str]:
    """The ids of *scores*, highest score first; equal scores in id order, so a result never depends on luck."""
    return sorted(scores, key=lambda item: (-scores[item], item))


def diverse(scores: Mapping[str, float], vectors: Mapping[str, list[float]], limit: int) -> list[str]:
    """Up to *limit* ids by maximal marginal relevance: relevant, and not a near copy of one already chosen.

    *scores* must be on the 0..1 scale of a cosine, or one of the two terms
    decides alone. An id with no usable vector counts as like nothing.
    """
    chosen: list[str] = []
    left = best_first(scores)
    while left and len(chosen) < limit:
        pick = max(
            left, key=lambda item: MMR_LAMBDA * scores[item] - (1 - MMR_LAMBDA) * _likeness(item, chosen, vectors)
        )
        chosen.append(pick)
        left.remove(pick)
    return chosen


def _likeness(item: str, chosen: list[str], vectors: Mapping[str, list[float]]) -> float:
    """The highest cosine between *item* and an id in *chosen*; 0 without a vector of the same size."""
    vector = vectors.get(item) or []
    others = (vectors.get(other) or [] for other in chosen)
    return max((cosine_similarity(vector, o) for o in others if vector and len(o) == len(vector)), default=0.0)
