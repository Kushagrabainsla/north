"""Atomic fact store for personal context, backed by SQLite + per-entry embeddings.

Each extracted fact is stored as one row, embedded individually, and retrieved
at agent load time by meaning and by words, merged by rank (utils/search.py).
This replaces the flat-markdown "load everything" approach with targeted
retrieval (up to 10 facts vs. full docs).

Facts live only here. The readable profile (user.md) is a view built from them
(memory/profile.py), and every caller reaches this store through the memory
gateway, which refreshes that view after each write.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import sqlite3
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from inference.models import DatesFn, EmbedFn
from memory.dedup import normalize_for_dedup as _normalize_for_dedup
from utils.db import open_db_connection
from utils.ids import generate_id
from utils.math import cosine_similarity
from utils.search import any_word_query, best_first, build_word_index, reciprocal_rank_fusion
from utils.secrets import CC_RE, SECRET_RE
from utils.time import local_timezone, localnow
from utils.vector_space import ensure_vector_space_reembed

logger = logging.getLogger(__name__)

# Secret detection lives in utils/secrets.py: cards need the same recognition for
# a different purpose (redacting a filled-in form before it is audit-logged), and
# two copies of these patterns would drift.
_SECRET_RE = SECRET_RE
_CC_RE = CC_RE


def _contains_secret(text: str) -> bool:
    """Check if text contains secrets, API keys, passwords, credit cards, etc."""
    return bool(_SECRET_RE.search(text) or _CC_RE.search(text))


_SCHEMA = """
CREATE TABLE IF NOT EXISTS context_facts (
    id              TEXT     NOT NULL PRIMARY KEY,
    content         TEXT     NOT NULL,
    category        TEXT     NOT NULL DEFAULT 'user',
    embedding       TEXT,
    updated_at      DATETIME NOT NULL,
    subject         TEXT     NOT NULL DEFAULT 'user',
    confidence      REAL     NOT NULL DEFAULT 0.8,
    status          TEXT     NOT NULL DEFAULT 'active',
    source_path     TEXT,
    source_hash     TEXT,
    source_mtime    REAL,
    evidence        TEXT,
    observed_at     DATETIME,
    superseded_by   TEXT,
    valid_from      TEXT,
    valid_until     TEXT,
    dates_checked   INTEGER  NOT NULL DEFAULT 0,
    about           TEXT,
    confirmed       INTEGER  NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_context_facts_cat_updated ON context_facts (category, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_context_facts_updated ON context_facts (updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_context_facts_cat_content ON context_facts (category, content);
"""

# Migration: add new columns and indexes if they don't exist (for existing databases)
_MIGRATION_STATEMENTS = [
    "ALTER TABLE context_facts ADD COLUMN subject TEXT NOT NULL DEFAULT 'user'",
    "ALTER TABLE context_facts ADD COLUMN confidence REAL NOT NULL DEFAULT 0.8",
    "ALTER TABLE context_facts ADD COLUMN status TEXT NOT NULL DEFAULT 'active'",
    "ALTER TABLE context_facts ADD COLUMN source_path TEXT",
    "ALTER TABLE context_facts ADD COLUMN source_hash TEXT",
    "ALTER TABLE context_facts ADD COLUMN source_mtime REAL",
    "ALTER TABLE context_facts ADD COLUMN evidence TEXT",
    "ALTER TABLE context_facts ADD COLUMN observed_at DATETIME",
    "ALTER TABLE context_facts ADD COLUMN superseded_by TEXT",
    "ALTER TABLE context_facts ADD COLUMN valid_from TEXT",
    "ALTER TABLE context_facts ADD COLUMN valid_until TEXT",
    "ALTER TABLE context_facts ADD COLUMN dates_checked INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE context_facts ADD COLUMN about TEXT",
    # 0 for a fact north found itself (the `remember` tool) and the user has not stated; see `_with_dates`.
    "ALTER TABLE context_facts ADD COLUMN confirmed INTEGER NOT NULL DEFAULT 1",
    "CREATE INDEX IF NOT EXISTS idx_context_facts_about ON context_facts (subject, about, status)",
    "CREATE INDEX IF NOT EXISTS idx_context_facts_cat_updated ON context_facts (category, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_context_facts_updated ON context_facts (updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_context_facts_cat_content ON context_facts (category, content)",
]

# Facts one recall returns at most. A fixed number, not a cutoff by score: the
# cutoff it replaces (top 3, then within 0.05 of the best) gave a median of 2
# facts and lost answers ranked 4th or 5th; the meaning floor below is what keeps
# a prompt that is about nothing from getting facts.
_FACT_LIMIT: int = 10
# Two facts at this cosine or above are one claim said twice; below it they are
# two facts, however many words they share. One bar for the check on insert and
# for the sweep. At 0.85 the sweep merged "paid biweekly on scheduled pay dates"
# into "qualifies for holiday pay if scheduled at least 20 hours", and the insert
# check, which then rewrote the older row in place, lost 79 of 96 answer turns on
# LongMemEval before any search ran; one install's 12 fact pairs at 0.85-0.92 were
# all different facts ("the relocation stipend may require repayment" against "may
# defer the relocation stipend"). Every pair that is genuinely one claim restated
# scored 0.93 or above.
_SAME_CLAIM_SIMILARITY: float = 0.93
# A fact enters recall by meaning only at this cosine or above; a fact that
# shares a word with the query enters by words whatever its cosine.
#
# The value belongs to the embedding model (BAAI/bge-small-en-v1.5), which puts
# any two short English texts at 0.5 or more. Against one install's 291 facts a
# greeting or small talk ("hey", "thanks", "sounds good", "how are you") scored
# 0.53-0.59 against its best fact, so the earlier floor of 0.30 let 280 of the
# 291 facts through for "hey". 28 of 30 known answers to real questions scored
# 0.62-0.82; of the two below 0.60, one shares words with its question and so
# still enters. A new embedding model needs this measured again.
#
# The floor cannot decide whether a task wants personal context: "deploy to
# production" has 22 facts above it. That is a property of the task, not of a
# cosine score.
_MEANING_FLOOR: float = 0.60
# An ended fact's merged score is multiplied by this. Near the top of both
# rankings 5% is about three rank places (2/61 * 0.95 = 2/64), so a current fact
# that scores about the same goes first, and an ended fact that is clearly the
# better answer ("what was my internship stipend") still comes back.
_ENDED_FACTOR: float = 0.95
# Candidates each ranking gives to the merge: deep enough that a fact ranked well
# by one list and poorly by the other still has a place to be found.
_FUSION_POOL: int = 50
# Retention cap: the store holds at most this many facts (oldest evicted on
# insert), which also bounds every cosine scan and the in-memory cache.
_MAX_FACTS_STORED: int = 5_000
# Dedup-on-insert only compares against the most recent rows per category  -
# an O(all rows) scan per insert does not scale and recent facts are the
# plausible duplicates anyway.
_DEDUP_SCAN_LIMIT: int = 500
# A fact is only *retrieved* while its status is this. Superseded rows stay in
# the table - they are the record of what was once true, and deleting them would
# make the change invisible - but they never reach a prompt again.
_STATUS_ACTIVE: str = "active"
_STATUS_SUPERSEDED: str = "superseded"
# What a fact is about: one thing with one current value, such as "penicillin
# allergy" or "employer". The newest thing the user said about it is its value,
# and stating it again retires the old one. Without it a correction was only one
# more fact: "User is allergic to penicillin" and "User is not allergic to
# penicillin" were both active, because noticing that two free-text facts
# contradict needed embeddings (unavailable that day) and a model call. Two facts
# with different labels are about different things, so they never merge.
_ABOUT_MAX_CHARS: int = 80
# Labels shown to extraction so a correction reuses the one already in use.
_ABOUT_LABELS_SHOWN: int = 200
# When a fact is true: calendar days (YYYY-MM-DD) in the zone set on the Settings
# page, either one unknown. A day is not an instant, so it is stored as the day and
# compares as text. A fact whose last day has passed is history: it stays on the
# Facts tab, marked ended, and leaves the profile. Recall still finds it, with
# its "(true until ...)" label and a small demotion (_ENDED_FACTOR), so "where
# did I intern" can be answered. That is decided when a fact is read, so nothing
# has to run at midnight for it to happen.
_CURRENT_SQL = f"status = '{_STATUS_ACTIVE}' AND (valid_until IS NULL OR valid_until >= ?)"
# Facts per call when older facts are given the dates their text states.
_DATES_BATCH = 40
# What the store gives up last when it hits the cap. Retention used to be pure
# recency, which is exactly backwards for a memory: `_touch_sync` bumps
# `updated_at` every time a duplicate is re-seen, so boilerplate that recurs in
# document after document stayed permanently fresh while "the user's name is ..."
# - written once, never restated - drifted toward eviction. Who someone is
# should be the last thing forgotten, not the first.
_TOPIC_RETENTION_RANK: dict[str, int] = {
    "identity": 0,
    "preferences": 1,
    "jobs": 2,
    "education": 2,
    "projects": 2,
    "skills": 3,
    "health": 3,
    "schedule": 3,
    "finances": 4,
    "other": 5,
}
_DEFAULT_RETENTION_RANK: int = 5


def _about_key(label: object) -> str | None:
    """*label* as a key: lower case, single spaces, no surrounding punctuation; None when empty."""
    if not isinstance(label, str):
        return None
    key = re.sub(r"\s+", " ", label).strip(" \t.,;:!?\"'()[]{}").casefold()
    return key[:_ABOUT_MAX_CHARS] or None


# Words that say how to forget, not what.
_NOT_NAMING = frozenset(
    {"user", "users", "forget", "remember", "everything", "anything", "all", "about", "fact", "facts", "please", "pls"}
)


def _naming_words(text: str) -> list[str]:
    return [w for w in _normalize_for_dedup(text).split() if w not in _NOT_NAMING and len(w) > 1]


def _same_word(a: str, b: str) -> bool:
    """Equal once a plural s is dropped, or sharing their first five letters ("allergy", "allergic")."""
    a, b = (w[:-1] if len(w) > 3 and w.endswith("s") else w for w in (a, b))
    return a == b or (len(a) >= 5 and len(b) >= 5 and a[:5] == b[:5])


def _names(words: list[str], text: str) -> bool:
    """Whether every one of *words* is in *text*."""
    present = _normalize_for_dedup(text).split()
    return all(any(_same_word(word, other) for other in present) for word in words)


def _today() -> str:
    return localnow().date().isoformat()


def _valid_day(value: object) -> str | None:
    """A YYYY-MM-DD day, or None for anything else."""
    try:
        return date.fromisoformat(str(value)).isoformat() if value else None
    except ValueError:
        return None


def _learned_day(observed_at: str | None) -> str | None:
    """The day a fact was learned, in the zone set on the Settings page."""
    try:
        learned = datetime.fromisoformat(observed_at) if observed_at else None
    except ValueError:
        return None
    return learned.astimezone(local_timezone()).date().isoformat() if learned else None


def _show_day(day: str) -> str:
    return date.fromisoformat(day).strftime("%b %-d, %Y")


def _with_dates(
    content: str,
    valid_from: str | None,
    valid_until: str | None,
    observed_at: str | None,
    found_in: str | None = None,
) -> str:
    """The fact with when it is true, so a model can tell the present from the past.

    North read an internship offer in September and kept "the internship is
    full-time" as a bare present-tense sentence two months after it ended. A fact
    with no dates says when it was learned instead, which is the next best clue.

    *found_in* is where north read a fact the user has not stated: it is shown as
    unconfirmed. Measured on concurrent agents, the label, not retraction, is what
    kept a wrong found fact from spreading (issue #82, item 9).
    """
    if valid_from and valid_until:
        note = f"true from {_show_day(valid_from)} until {_show_day(valid_until)}"
    elif valid_until:
        note = f"true until {_show_day(valid_until)}"
    elif valid_from:
        note = f"true {'since' if valid_from <= _today() else 'from'} {_show_day(valid_from)}"
    elif learned := _learned_day(observed_at):
        note = f"noted {_show_day(learned)}"
    else:
        note = ""
    if found_in is not None:
        note = "; ".join(part for part in (note, f"unconfirmed: north read it in {found_in or 'a source'}") if part)
    return f"{content} ({note})" if note else content


def _found_in(row: Any) -> str | None:
    """Where north read an unconfirmed fact (a row with `confirmed` and `source_path`), or None when confirmed."""
    return None if row["confirmed"] else (row["source_path"] or "")


# The columns `_dated_text` reads.
_TEXT_COLUMNS = "content, valid_from, valid_until, observed_at, confirmed, source_path"


def _dated_text(row: Any) -> str:
    """A fact row (with _TEXT_COLUMNS) as a model reads it: its text with when it is true and where it was found."""
    return _with_dates(row["content"], row["valid_from"], row["valid_until"], row["observed_at"], _found_in(row))


def _category_sql(allowed: frozenset[str] | None, column: str) -> tuple[str, list[str]]:
    """An `AND <column> IN (...)` clause and its values; empty when every category is allowed."""
    if allowed is None:
        return "", []
    return f" AND {column} IN ({','.join('?' * len(allowed))})", sorted(allowed)


def _retention_rank_sql() -> str:
    """A CASE expression mapping a fact's category to its retention rank.

    Built from _TOPIC_RETENTION_RANK rather than written out, so the ordering has
    exactly one definition. Categories outside the topic set - facts learned in
    conversation, filed under their context document - take the default rank.
    """
    whens = " ".join(f"WHEN category = '{topic}' THEN {rank}" for topic, rank in sorted(_TOPIC_RETENTION_RANK.items()))
    return f"(CASE {whens} ELSE {_DEFAULT_RETENTION_RANK} END)"


class FactStore:
    """Per-fact storage with per-entry embeddings for semantic context injection.

    Extractions write atomic facts here (one sentence each). Context injection
    queries by meaning and by words instead of loading entire markdown documents.
    When embedding is unavailable, the word ranking alone answers.
    """

    def __init__(
        self,
        db_path: Path,
        embed_fn: EmbedFn,
        embedding_model: str = "",
        dates_fn: DatesFn | None = None,
    ) -> None:
        self._db_path = db_path
        self._embed_fn = embed_fn
        self._dates_fn = dates_fn
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with open_db_connection(self._db_path) as conn:
            conn.executescript(_SCHEMA)
            self._run_migrations(conn)
            with contextlib.suppress(sqlite3.OperationalError):  # no FTS5: recall by meaning alone
                build_word_index(conn, "context_facts", "content")
        # A fact is not derived data - the document it was extracted from may be
        # long gone - so a model change clears its vector and keeps its content,
        # and `backfill_embeddings` re-embeds it. Until that runs the store still
        # answers, by words rather than by meaning. The return value is not
        # kept: the backfill has to run anyway for facts written while the
        # embedder was down, and it is a no-op when there is nothing to embed.
        ensure_vector_space_reembed(self._db_path, embedding_model, (("context_facts", "embedding"),))

    def _mark_superseded_sync(self, fact_ids: list[str], replaced_by: str | None) -> int:
        if not fact_ids:
            return 0
        now = datetime.now(UTC).isoformat()
        with open_db_connection(self._db_path) as conn:
            placeholders = ",".join("?" for _ in fact_ids)
            return conn.execute(
                f"UPDATE context_facts SET status = ?, superseded_by = ?, updated_at = ? "  # noqa: S608
                f"WHERE id IN ({placeholders})",
                (_STATUS_SUPERSEDED, replaced_by, now, *fact_ids),
            ).rowcount

    async def date_facts(self) -> int:
        """Give older facts the dates their own text states. Returns how many got one.

        Facts written before dates existed, and facts from reading your files,
        say "May 26 through August 14, 2026" in the sentence but nowhere North
        can act on, so they stayed current forever. Each fact is checked once,
        found dates or not, so later runs only see new facts. Relative words are
        resolved against the day the fact was learned.
        """
        if self._dates_fn is None:
            return 0
        rows = await asyncio.to_thread(self._undated_sync)
        dated = 0
        for start in range(0, len(rows), _DATES_BATCH):
            batch = rows[start : start + _DATES_BATCH]
            try:
                found = await self._dates_fn(
                    [(content, _learned_day(observed) or "") for _, content, observed in batch]
                )
            except Exception:
                logger.warning("FactStore: dating facts failed - the rest wait for the next run", exc_info=True)
                break
            updates: list[tuple[str | None, str | None, str]] = []
            for index, (fact_id, _, _) in enumerate(batch):
                valid_from, valid_until = (_valid_day(day) for day in found.get(index, (None, None)))
                if valid_from and valid_until and valid_until < valid_from:
                    valid_from = valid_until = None  # a reversed range is a misreading, not a fact
                updates.append((valid_from, valid_until, fact_id))
            await asyncio.to_thread(self._set_dates_sync, updates)
            dated += sum(1 for valid_from, valid_until, _ in updates if valid_from or valid_until)
        if dated:
            logger.info("FactStore: gave %d older fact(s) the dates their text states", dated)
        return dated

    def _undated_sync(self) -> list[tuple[str, str, str | None]]:
        with open_db_connection(self._db_path) as conn:
            # Facts from one document side by side, so they land in one batch: "the
            # internship lasts 12 weeks" can only share the dates of "the internship
            # runs May 26 through August 14" when the model sees both.
            rows = conn.execute(
                "SELECT id, content, observed_at FROM context_facts WHERE status = ? AND dates_checked = 0 "
                "ORDER BY source_path, rowid",
                (_STATUS_ACTIVE,),
            ).fetchall()
        return [(r["id"], r["content"], r["observed_at"]) for r in rows]

    def _set_dates_sync(self, updates: list[tuple[str | None, str | None, str]]) -> None:
        with open_db_connection(self._db_path) as conn:
            conn.executemany(
                "UPDATE context_facts SET valid_from = COALESCE(?, valid_from), "
                "valid_until = COALESCE(?, valid_until), dates_checked = 1 WHERE id = ?",
                updates,
            )

    async def deduplicate(self) -> int:
        """Retire near-duplicate facts, keeping the most informative of each set.

        Dedup normally happens on insert, but it compares in whatever embedding
        space was current at the time. Vectors written under a previous model were
        scored on a different scale, so pairs that are plainly the same claim
        survived - a real store held the same fact about hourly pay three times
        over. Re-embedding fixes the vectors but not the rows, so this sweeps once
        afterwards, at _SAME_CLAIM_SIMILARITY.

        Survivor of each pair is the longer text: between "paid $70 per hour" and
        "paid $70 per hour, with payments made biweekly", the second states
        everything the first does. Losers are superseded, not deleted, so the
        merge stays inspectable.
        """
        rows = await asyncio.to_thread(self._active_with_vectors_sync)
        if len(rows) < 2:
            return 0
        retired: dict[str, str] = {}
        for i, (id_a, text_a, emb_a, about_a) in enumerate(rows):
            if id_a in retired:
                continue
            for id_b, text_b, emb_b, about_b in rows[i + 1 :]:
                # A fact already retired cannot be either party: not a loser
                # twice, and not a survivor, or the pointer would lead to a row
                # that is itself superseded.
                if id_b in retired or len(emb_a) != len(emb_b):
                    continue
                # Labelled differently, they are about different things however alike they read.
                if about_a and about_b and about_a != about_b:
                    continue
                if cosine_similarity(emb_a, emb_b) < _SAME_CLAIM_SIMILARITY:
                    continue
                # Keep the longer text; it is the one that loses nothing.
                if len(text_b) > len(text_a):
                    retired[id_a] = id_b
                    break
                retired[id_b] = id_a
        if not retired:
            return 0
        for loser, winner in retired.items():
            await asyncio.to_thread(self._mark_superseded_sync, [loser], winner)
        logger.info("FactStore: merged %d duplicate fact(s) left by a previous embedding space", len(retired))
        return len(retired)

    def _active_with_vectors_sync(self) -> list[tuple[str, str, list[float], str | None]]:
        with open_db_connection(self._db_path) as conn:
            rows = conn.execute(
                "SELECT id, content, embedding, about FROM context_facts "
                "WHERE status = ? AND embedding IS NOT NULL AND embedding != '' AND embedding != '[]' "
                "ORDER BY updated_at DESC",
                (_STATUS_ACTIVE,),
            ).fetchall()
        out: list[tuple[str, str, list[float], str | None]] = []
        for r in rows:
            try:
                emb = json.loads(r["embedding"])
            except (json.JSONDecodeError, ValueError):
                continue
            if emb:
                out.append((r["id"], r["content"], emb, r["about"]))
        return out

    async def render_profile(
        self, topic_order: list[str] | None = None, per_topic: int = 8, always_full: frozenset[str] = frozenset()
    ) -> str:
        """Render the active facts as a readable profile, grouped by topic.

        The profile document used to be a by-product of bootstrap, written once
        from the files it happened to read that run. That makes it stale the
        moment anything is learned, superseded or recovered afterwards - and
        rebuilding it meant re-reading every file. Deriving it from the store
        instead means it is always the store, just readable.

        It answers the question a ranked list cannot: "what do you know about
        me?" has no single best fact, so the summary is the answer.
        """
        rows = await asyncio.to_thread(self._active_by_topic_sync)
        if not rows:
            return ""
        order = topic_order or sorted(rows)

        def section(topic: str) -> str | None:
            items = rows.get(topic)
            if not items:
                return None
            # Rendering every fact is not a profile, it is the store again: 265
            # facts came to 33k characters, some 8k tokens on every turn of every
            # general-agent loop. A profile is the shape of a person, so each
            # topic contributes its most recent few and the detail stays in the
            # facts, where a specific question can retrieve it.
            shown = items if topic in always_full else items[:per_topic]
            body = "\n".join(f"- {i}" for i in shown)
            if len(items) > len(shown):
                body += f"\n- ...and {len(items) - len(shown)} more {topic} facts"
            return f"## {topic.capitalize()}\n{body}"

        sections = [s for s in (section(t) for t in order) if s]
        sections += [s for s in (section(t) for t in sorted(set(rows) - set(order))) if s]
        if not sections:
            return ""
        return "# User Profile\n\n" + "\n\n".join(sections)

    def _active_by_topic_sync(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        with open_db_connection(self._db_path) as conn:
            rows = conn.execute(
                f"SELECT category, {_TEXT_COLUMNS} "
                f"FROM context_facts WHERE {_CURRENT_SQL} ORDER BY category, updated_at DESC",
                (_today(),),
            ).fetchall()
        for r in rows:
            out.setdefault(r["category"], []).append(_dated_text(r))
        return out

    async def backfill_embeddings(self, batch_size: int = 128) -> int:
        """Embed every fact that has no vector. Returns how many were embedded.

        Runs after a model change and on any fact written while the embedder was
        down. Batched, because one call per fact would pay the model's per-call
        overhead hundreds of times over.
        """
        pending = await asyncio.to_thread(self._unembedded_sync)
        if not pending:
            return 0
        done = 0
        for start in range(0, len(pending), batch_size):
            batch = pending[start : start + batch_size]
            try:
                vectors = await self._embed_fn([content for _, content in batch])
            except Exception:
                logger.warning("FactStore: backfill batch failed - leaving it for the next run", exc_info=True)
                break
            if len(vectors) != len(batch):
                logger.warning("FactStore: backfill got %d vectors for %d facts - stopping", len(vectors), len(batch))
                break
            await asyncio.to_thread(
                self._store_embeddings_sync,
                [(fact_id, json.dumps(vec)) for (fact_id, _), vec in zip(batch, vectors, strict=True)],
            )
            done += len(batch)
        if done:
            logger.info("FactStore: re-embedded %d fact(s) into the current embedding space", done)
        return done

    def _unembedded_sync(self) -> list[tuple[str, str]]:
        with open_db_connection(self._db_path) as conn:
            rows = conn.execute(
                "SELECT id, content FROM context_facts WHERE embedding IS NULL OR embedding = '' OR embedding = '[]'"
            ).fetchall()
        return [(r["id"], r["content"]) for r in rows]

    def _store_embeddings_sync(self, pairs: list[tuple[str, str]]) -> None:
        with open_db_connection(self._db_path) as conn:
            conn.executemany("UPDATE context_facts SET embedding = ? WHERE id = ?", [(e, i) for i, e in pairs])

    def _run_migrations(self, conn) -> None:
        """Run schema migrations for existing databases."""
        for stmt in _MIGRATION_STATEMENTS:
            with contextlib.suppress(Exception):
                # Column may already exist; ignore
                conn.execute(stmt)

    async def add_fact(
        self,
        content: str,
        category: str = "user",
        subject: str = "user",
        confidence: float = 0.8,
        status: str = "active",
        source_path: str | None = None,
        source_hash: str | None = None,
        source_mtime: float | None = None,
        evidence: str | None = None,
        valid_from: str | None = None,
        valid_until: str | None = None,
        dates_checked: bool = True,
        about: str | None = None,
        said_at: datetime | None = None,
        confirmed: bool = True,
    ) -> bool:
        """Embed and persist one fact, with where it came from. Returns True when a new row was inserted.

        *about* names what the fact is about ("penicillin allergy"). The newest
        fact said about it, by *said_at* (now when not given), is its one
        current value; the others are kept, superseded. See `_state_about`.

        Dedup is two-layered and lives entirely in the store (bootstrap and the
        normal pipeline share this exact path):

        1. Exact match - deterministic, needs no embeddings. If an identical
           fact already exists in the same category, its ``updated_at`` is
           refreshed (recency bump) and False is returned. This is the defense
           that keeps identical facts from flooding the store even while the
           embedding provider is rate-limited or down (e.g. 429s).
        2. Cosine similarity - semantic. When an embedding was produced and a
           recent fact in the same category scores >= _SAME_CLAIM_SIMILARITY, it
           is the same claim said again: the new row is the current value and the
           older is kept, superseded, as for a label. Nothing is overwritten, so
           no wording is lost, and below the bar both facts stay current.

        *valid_from* and *valid_until* are the days the fact is true between, when
        its source said. *dates_checked* says the caller has considered dates, so
        the one-time pass that dates older facts skips this one; a writer that
        did not (bootstrap, the remember tool) passes False.

        *subject*, *confidence*, *source_path*, *source_hash*, *source_mtime* and
        *evidence* are provenance. *confirmed* is False for a fact north found
        itself and the user has not stated; a later confirmed statement of the
        same fact confirms it.

        Silently skips empty content.
        """
        content = content.strip()
        if not content:
            return False
        dates = (_valid_day(valid_from), _valid_day(valid_until))

        # Filter secrets before persistence - defense in depth
        if _contains_secret(content):
            logger.warning("FactStore: rejected fact containing secret/credential")
            return False

        if (key := _about_key(about)) is not None:
            return await self._state_about(
                content,
                category,
                key,
                said_at or datetime.now(UTC),
                dates,
                dates_checked,
                subject=subject,
                confidence=confidence,
                status=status,
                source_path=source_path,
                source_hash=source_hash,
                source_mtime=source_mtime,
                evidence=evidence,
                confirmed=confirmed,
            )

        # Exact-match dedup runs BEFORE any embedding call: identical content
        # is a duplicate by definition, and skipping the embed for it saves
        # rate-limit budget as well as rows.
        if await asyncio.to_thread(self._find_exact_sync, category, content):
            await asyncio.to_thread(self._touch_sync, category, content, dates, confirmed)
            return False

        # Normalized text dedup (catches paraphrases like
        # "User studies CS at SJSU" vs "User studies computer science at San Jose State University")
        matched_id = await asyncio.to_thread(self._find_normalized_sync, category, content)
        if matched_id:
            await asyncio.to_thread(self._touch_by_id_sync, matched_id, dates, confirmed)
            return False
        new_emb: list[float] = []
        try:
            embeddings = await self._embed_fn([content])
            new_emb = embeddings[0] if embeddings else []
            emb_json = json.dumps(new_emb) if new_emb else json.dumps([])
        except Exception:
            logger.warning("FactStore: embed failed - storing fact without embedding")
            emb_json = json.dumps([])

        same_id = None
        if new_emb:
            same_id = await asyncio.to_thread(self._find_similar_sync, category, new_emb, _SAME_CLAIM_SIMILARITY)

        inserted, fact_id = await asyncio.to_thread(
            self._insert_sync,
            content,
            category,
            emb_json,
            subject,
            confidence,
            status,
            source_path,
            source_hash,
            source_mtime,
            evidence,
            dates,
            dates_checked,
            confirmed=confirmed,
        )
        if same_id:
            # The newest wording is the current one; the older stays as an earlier value, as for a label.
            await asyncio.to_thread(self._mark_superseded_sync, [same_id], fact_id)
        return inserted

    async def _state_about(
        self,
        content: str,
        category: str,
        about: str,
        said_at: datetime,
        dates: tuple[str | None, str | None],
        dates_checked: bool,
        **provenance: Any,
    ) -> bool:
        """Store a fact about *about*, and keep only the newest thing said about it current.

        Only this and the duplicate check retire a fact: a model that judged which older facts a new one
        makes untrue retired the user's visa status after one answer on a job form.

        Newest by when it was said, not when it was stored: extraction reads a
        backlog several messages at a time, and a correction stored before the
        message it corrects must still win. Saying something again makes it
        current again, even when it was replaced in between. No embedding is
        needed to decide any of this, and none is compared: "allergic to
        penicillin" and "allergic to amoxicillin" are close in meaning and are
        two different facts.
        """
        subject = str(provenance.get("subject") or "user")
        said = said_at.isoformat()
        confirmed = bool(provenance.get("confirmed", True))
        fact_id = await asyncio.to_thread(self._restate_sync, category, subject, about, content, said, dates, confirmed)
        inserted = fact_id is None
        if inserted:
            new_emb = await self._embedding(content)
            _, fact_id = await asyncio.to_thread(
                self._insert_sync,
                content,
                category,
                json.dumps(new_emb),
                subject,
                provenance.get("confidence", 0.8),
                provenance.get("status", _STATUS_ACTIVE),
                provenance.get("source_path"),
                provenance.get("source_hash"),
                provenance.get("source_mtime"),
                provenance.get("evidence"),
                dates,
                dates_checked,
                about,
                said,
                confirmed=confirmed,
            )
        retired = await asyncio.to_thread(self._keep_newest_sync, subject, about)
        if retired:
            logger.info("FactStore: %d older fact(s) about %r replaced by %r", retired, about, content[:80])
        return inserted

    async def _embedding(self, text: str) -> list[float]:
        """The embedding of *text*; [] when the embedder fails, so the fact is stored or recalled by its words."""
        try:
            embeddings = await self._embed_fn([text])
        except Exception:
            logger.warning("FactStore: embed failed - using the words alone")
            return []
        return embeddings[0] if embeddings and embeddings[0] else []

    def _restate_sync(
        self,
        category: str,
        subject: str,
        about: str,
        content: str,
        said: str,
        dates: tuple[str | None, str | None],
        confirmed: bool = True,
    ) -> str | None:
        """The id of the current fact saying *content* about *about* - or saying it with no label - now restated.

        A fact stored before labels existed takes the label. None when no
        current fact says it. A confirmed restatement confirms a found fact; a found one
        never unconfirms what the user stated.
        """
        normalized = _normalize_for_dedup(content)
        with open_db_connection(self._db_path) as conn:
            rows = conn.execute(
                "SELECT id, content FROM context_facts WHERE status = ? AND category = ? AND subject = ? "
                "AND (about = ? OR about IS NULL) ORDER BY about IS NULL, updated_at DESC LIMIT ?",
                (_STATUS_ACTIVE, category, subject, about, _DEDUP_SCAN_LIMIT),
            ).fetchall()
            match = next((r["id"] for r in rows if _normalize_for_dedup(r["content"]) == normalized), None)
            if match is not None:
                conn.execute(
                    "UPDATE context_facts SET about = ?, updated_at = ?, "
                    "observed_at = MAX(COALESCE(observed_at, updated_at), ?), "
                    "valid_from = COALESCE(?, valid_from), valid_until = COALESCE(?, valid_until), "
                    "confirmed = MAX(confirmed, ?) WHERE id = ?",
                    (about, datetime.now(UTC).isoformat(), said, *dates, int(confirmed), match),
                )
        return match

    def _keep_newest_sync(self, subject: str, about: str) -> int:
        """Supersede every current fact about *about* but the newest said. Returns how many."""
        with open_db_connection(self._db_path) as conn:
            rows = conn.execute(
                "SELECT id FROM context_facts WHERE status = ? AND subject = ? AND about = ? "
                "ORDER BY COALESCE(observed_at, updated_at) DESC, rowid DESC",
                (_STATUS_ACTIVE, subject, about),
            ).fetchall()
        if len(rows) < 2:
            return 0
        return self._mark_superseded_sync([r["id"] for r in rows[1:]], rows[0]["id"])

    async def abouts(self, subject: str = "user") -> list[str]:
        """What current facts about *subject* are about, most recently stated first."""
        return await asyncio.to_thread(self._abouts_sync, subject)

    def _abouts_sync(self, subject: str) -> list[str]:
        with open_db_connection(self._db_path) as conn:
            rows = conn.execute(
                "SELECT about FROM context_facts WHERE status = ? AND subject = ? AND about IS NOT NULL "
                "GROUP BY about ORDER BY MAX(COALESCE(observed_at, updated_at)) DESC LIMIT ?",
                (_STATUS_ACTIVE, subject, _ABOUT_LABELS_SHOWN),
            ).fetchall()
        return [r["about"] for r in rows]

    async def search(
        self,
        query: str,
        max_results: int = _FACT_LIMIT,
        allowed_categories: frozenset[str] | None = None,
    ) -> list[str]:
        """Return up to max_results fact strings for *query*, best first."""
        return [text for _, text in await self.search_with_ids(query, max_results, allowed_categories)]

    async def search_with_ids(
        self,
        query: str,
        max_results: int = _FACT_LIMIT,
        allowed_categories: frozenset[str] | None = None,
        boost: Callable[[list[str]], dict[str, float]] | None = None,
    ) -> list[tuple[str, str]]:
        """Return up to max_results (fact id, fact text) pairs for *query*, best first.

        Two rankings are merged by rank (utils/search.py): by meaning, the facts
        at _MEANING_FLOOR cosine or above; by words, the facts that hold a word
        of the query, ranked by bm25. A fact in neither list is not returned, so
        a greeting gets no facts. When the query cannot be embedded, the word
        ranking alone answers. An ended fact is returned with its "(true until
        ...)" label and a small demotion (_ENDED_FACTOR). A superseded fact never is.

        The id lets a task's record say which facts it was given, so their use can
        be measured (#85). When *allowed_categories* is given, only facts in those
        categories are considered, so a caller never receives a fact it is not
        permitted to read.

        *boost* maps fact ids to a score added to their similarity before the
        meaning ranking is ordered (#91), so a fact tasks keep using moves up.
        """
        if allowed_categories is not None and not allowed_categories:
            return []
        qvec = await self._embedding(query)
        meaning = await asyncio.to_thread(self._meaning_ranking_sync, qvec, allowed_categories) if qvec else []
        if boost is not None and meaning:
            boosts = boost([fact_id for fact_id, _ in meaning])
            meaning.sort(key=lambda row: row[1] + boosts.get(row[0], 0.0), reverse=True)
        words = await asyncio.to_thread(self._word_ranking_sync, query, allowed_categories)
        scores = reciprocal_rank_fusion([fact_id for fact_id, _ in meaning], words)
        if not scores:
            return []
        rows = await asyncio.to_thread(self._recall_rows_sync, list(scores))
        today = _today()
        for fact_id, row in rows.items():
            if row["valid_until"] and row["valid_until"] < today:
                scores[fact_id] *= _ENDED_FACTOR
        return [(fact_id, _dated_text(rows[fact_id])) for fact_id in best_first(scores) if fact_id in rows][
            :max_results
        ]

    def _meaning_ranking_sync(
        self, qvec: list[float], allowed_categories: frozenset[str] | None
    ) -> list[tuple[str, float]]:
        """(id, cosine) of the facts at _MEANING_FLOOR or above, best first; [] when sqlite-vec is unavailable.

        A vector of another size (a row the re-embed has not reached) is left out
        in SQL: sqlite-vec raises on it, and one such row would empty the ranking.
        """
        scope, values = _category_sql(allowed_categories, "category")
        sql = (
            "SELECT id, similarity FROM (SELECT id, 1.0 - vec_distance_cosine(embedding, ?) AS similarity "
            "FROM context_facts WHERE status = ? AND embedding IS NOT NULL AND embedding != '' "
            f"AND embedding != '[]' AND vec_length(embedding) = ?{scope}) "
            "WHERE similarity >= ? ORDER BY similarity DESC LIMIT ?"
        )
        params = [json.dumps(qvec), _STATUS_ACTIVE, len(qvec), *values, _MEANING_FLOOR, _FUSION_POOL]
        try:
            with open_db_connection(self._db_path) as conn:
                rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            logger.warning("FactStore: meaning search unavailable - recalling by words alone", exc_info=True)
            return []
        return [(r["id"], r["similarity"]) for r in rows]

    def _word_ranking_sync(self, query: str, allowed_categories: frozenset[str] | None) -> list[str]:
        """Ids of the facts that hold a word of *query*, best bm25 first; [] without FTS5."""
        match = any_word_query(query)
        if not match:
            return []
        scope, values = _category_sql(allowed_categories, "f.category")
        try:
            with open_db_connection(self._db_path) as conn:
                rows = conn.execute(
                    "SELECT f.id FROM context_facts_fts JOIN context_facts f ON f.rowid = context_facts_fts.rowid "
                    f"WHERE context_facts_fts MATCH ? AND f.status = ?{scope} "
                    "ORDER BY context_facts_fts.rank LIMIT ?",
                    (match, _STATUS_ACTIVE, *values, _FUSION_POOL),
                ).fetchall()
        except sqlite3.OperationalError:
            logger.warning("FactStore: word search unavailable - recalling by meaning alone", exc_info=True)
            return []
        return [r["id"] for r in rows]

    def _recall_rows_sync(self, fact_ids: list[str]) -> dict[str, Any]:
        with open_db_connection(self._db_path) as conn:
            rows = conn.execute(
                f"SELECT id, {_TEXT_COLUMNS} FROM context_facts WHERE id IN ({','.join('?' * len(fact_ids))})",  # noqa: S608
                fact_ids,
            ).fetchall()
        return {r["id"]: r for r in rows}

    async def count(self, category: str | None = None) -> int:
        """Total facts, or only those in *category* when given."""
        return await asyncio.to_thread(self._count_sync, category)

    async def count_findable(self, allowed_categories: frozenset[str] | None = None) -> int:
        """How many facts a search can find: the active ones, in *allowed_categories* when given."""
        return await asyncio.to_thread(self._count_findable_sync, allowed_categories)

    def _count_findable_sync(self, allowed_categories: frozenset[str] | None) -> int:
        sql, params = "SELECT COUNT(*) FROM context_facts WHERE status = ?", [_STATUS_ACTIVE]
        if allowed_categories is not None:
            if not allowed_categories:
                return 0
            sql += f" AND category IN ({','.join('?' for _ in allowed_categories)})"
            params.extend(sorted(allowed_categories))
        with open_db_connection(self._db_path) as conn:
            return conn.execute(sql, params).fetchone()[0]

    async def count_in_categories(self, categories: Iterable[str]) -> int:
        """How many facts sit in any of *categories*.

        Bootstrap files its facts under a topic rather than one flat category, so
        "has bootstrap already run?" is a question about a *set* of categories -
        and it must stay distinguishable from facts learned in conversation,
        which are filed under their context document instead.
        """
        names = [c for c in categories if c]
        if not names:
            return 0
        return await asyncio.to_thread(self._count_in_categories_sync, names)

    def _count_in_categories_sync(self, names: list[str]) -> int:
        placeholders = ",".join("?" for _ in names)
        with open_db_connection(self._db_path) as conn:
            return conn.execute(
                f"SELECT COUNT(*) FROM context_facts WHERE category IN ({placeholders})",  # noqa: S608
                names,
            ).fetchone()[0]

    async def all_facts(self, category: str | None = None) -> list[dict]:
        """Return all facts for web UI display, optionally filtered by category."""
        return await asyncio.to_thread(self._all_facts_sync, category)

    async def update_fact(
        self,
        fact_id: str,
        content: str,
        category: str | None = None,
        dates: tuple[str | None, str | None] | None = None,
    ) -> bool:
        """Change a fact's text, and its topic or dates when given. *dates* None leaves them as they are."""
        content = content.strip()
        if not content or _contains_secret(content):
            return False
        try:
            vectors = await self._embed_fn([content])
            embedding = json.dumps(vectors[0] if vectors else [])
        except Exception:
            embedding = json.dumps([])
        return await asyncio.to_thread(self._update_fact_sync, fact_id, content, category, embedding, dates)

    def _update_fact_sync(
        self,
        fact_id: str,
        content: str,
        category: str | None,
        embedding: str,
        dates: tuple[str | None, str | None] | None,
    ) -> bool:
        sets = ["content=?", "embedding=?", "updated_at=?"]
        params: list[Any] = [content, embedding, datetime.now(UTC).isoformat()]
        if category is not None:
            sets.append("category=?")
            params.append(category)
        if dates is not None:
            sets += ["valid_from=?", "valid_until=?", "dates_checked=1"]
            params += [_valid_day(dates[0]), _valid_day(dates[1])]
        with open_db_connection(self._db_path) as conn:
            result = conn.execute(f"UPDATE context_facts SET {', '.join(sets)} WHERE id=?", (*params, fact_id))  # noqa: S608
        return result.rowcount > 0

    async def matching(self, what: str) -> list[dict]:
        """The facts that *what* names, current or earlier: every word of it is in the fact or its label.

        Words, not embeddings: what to forget is chosen by a person reading the
        list, so it must not depend on whether the embedding model loaded, and a
        fact that only resembles the words is not one they named.
        """
        words = _naming_words(what)
        if not words:
            return []
        rows = await asyncio.to_thread(self._all_facts_sync, None)
        return [row for row in rows if _names(words, f"{row['content']} {row.get('about') or ''}")]

    async def forget(self, fact_ids: Iterable[str]) -> list[str]:
        """Delete these facts and the earlier values of what they are about. Returns what was deleted."""
        return await asyncio.to_thread(self._forget_sync, list(fact_ids))

    def _forget_sync(self, fact_ids: list[str]) -> list[str]:
        if not fact_ids:
            return []
        placeholders = ",".join("?" for _ in fact_ids)
        with open_db_connection(self._db_path) as conn:
            rows = conn.execute(
                f"SELECT id, content FROM context_facts WHERE id IN ({placeholders}) "  # noqa: S608 - placeholders only
                f"OR (about IS NOT NULL AND (subject, about) IN "
                f"(SELECT subject, about FROM context_facts WHERE id IN ({placeholders})))",
                (*fact_ids, *fact_ids),
            ).fetchall()
            ids = [r["id"] for r in rows]
            conn.execute(
                f"DELETE FROM context_facts WHERE id IN ({','.join('?' for _ in ids)})",  # noqa: S608 - placeholders only
                ids,
            )
        return [r["content"] for r in rows]

    async def delete_fact(self, fact_id: str) -> bool:
        return await asyncio.to_thread(self._delete_fact_sync, fact_id)

    def _delete_fact_sync(self, fact_id: str) -> bool:
        with open_db_connection(self._db_path) as conn:
            return conn.execute("DELETE FROM context_facts WHERE id=?", (fact_id,)).rowcount > 0

    def _find_exact_sync(self, category: str, content: str) -> bool:
        """True if an identical current fact exists in *category*.

        A retired one does not count, here or in the two lookups below: the fact was
        found retired and left so, and saying it again changed nothing.
        """
        with open_db_connection(self._db_path) as conn:
            row = conn.execute(
                "SELECT 1 FROM context_facts WHERE status = ? AND category = ? AND content = ? LIMIT 1",
                (_STATUS_ACTIVE, category, content),
            ).fetchone()
        return row is not None

    def _find_normalized_sync(self, category: str, content: str) -> str | None:
        """Find a current fact with normalized text match in *category*.

        Returns the id of the matching fact if found, else None.
        """
        normalized = _normalize_for_dedup(content)
        if not normalized:
            return None
        with open_db_connection(self._db_path) as conn:
            rows = conn.execute(
                "SELECT id, content FROM context_facts WHERE status = ? AND category = ? "
                "ORDER BY updated_at DESC LIMIT ?",
                (_STATUS_ACTIVE, category, _DEDUP_SCAN_LIMIT),
            ).fetchall()
        for row in rows:
            existing_normalized = _normalize_for_dedup(row["content"])
            if existing_normalized == normalized:
                return row["id"]
        return None

    def _touch_sync(
        self,
        category: str,
        content: str,
        dates: tuple[str | None, str | None] = (None, None),
        confirmed: bool = True,
    ) -> None:
        """Refresh recency of an existing fact (exact-match dedup path), adding any dates now known."""
        with open_db_connection(self._db_path) as conn:
            conn.execute(
                "UPDATE context_facts SET updated_at = ?, valid_from = COALESCE(?, valid_from), "
                "valid_until = COALESCE(?, valid_until), confirmed = MAX(confirmed, ?) "
                "WHERE status = ? AND category = ? AND content = ?",
                (datetime.now(UTC).isoformat(), *dates, int(confirmed), _STATUS_ACTIVE, category, content),
            )

    def _touch_by_id_sync(
        self, fact_id: str, dates: tuple[str | None, str | None] = (None, None), confirmed: bool = True
    ) -> None:
        """Refresh recency of an existing fact by ID (normalized dedup path), adding any dates now known."""
        with open_db_connection(self._db_path) as conn:
            conn.execute(
                "UPDATE context_facts SET updated_at = ?, valid_from = COALESCE(?, valid_from), "
                "valid_until = COALESCE(?, valid_until), confirmed = MAX(confirmed, ?) WHERE id = ?",
                (datetime.now(UTC).isoformat(), *dates, int(confirmed), fact_id),
            )

    def _find_similar_sync(self, category: str, emb: list[float], threshold: float) -> str | None:
        """Return the id of a recent current fact in *category* with similarity >= threshold, or None.

        Bounded to the most recent _DEDUP_SCAN_LIMIT rows so insert cost does
        not grow with total store size.
        """
        emb_json = json.dumps(emb)
        try:
            sql = """
            SELECT id FROM (
                SELECT id, (1.0 - vec_distance_cosine(embedding, ?)) as sim
                FROM context_facts
                WHERE status = ? AND category = ?
                  AND embedding IS NOT NULL AND embedding != '' AND embedding != '[]'
                ORDER BY updated_at DESC LIMIT ?
            )
            WHERE sim >= ?
            ORDER BY sim DESC LIMIT 1
            """
            with open_db_connection(self._db_path) as conn:
                row = conn.execute(sql, (emb_json, _STATUS_ACTIVE, category, _DEDUP_SCAN_LIMIT, threshold)).fetchone()
                if row is not None:
                    return row["id"]
                return None
        except Exception:
            pass

        with open_db_connection(self._db_path) as conn:
            rows = conn.execute(
                "SELECT id, embedding FROM context_facts WHERE status = ? AND category = ? "
                "ORDER BY updated_at DESC LIMIT ?",
                (_STATUS_ACTIVE, category, _DEDUP_SCAN_LIMIT),
            ).fetchall()
        for row in rows:
            if not row["embedding"]:
                continue
            try:
                existing_emb = json.loads(row["embedding"])
                if existing_emb and cosine_similarity(emb, existing_emb) >= threshold:
                    return row["id"]
            except (json.JSONDecodeError, ValueError):
                pass
        return None

    def _insert_sync(
        self,
        content: str,
        category: str,
        emb_json: str,
        subject: str = "user",
        confidence: float = 0.8,
        status: str = "active",
        source_path: str | None = None,
        source_hash: str | None = None,
        source_mtime: float | None = None,
        evidence: str | None = None,
        dates: tuple[str | None, str | None] = (None, None),
        dates_checked: bool = False,
        about: str | None = None,
        observed_at: str | None = None,
        confirmed: bool = True,
    ) -> tuple[bool, str]:
        """Insert *content* as a new row; returns (True, fact_id)."""
        now = datetime.now(UTC).isoformat()
        with open_db_connection(self._db_path) as conn:
            fact_id = generate_id()
            conn.execute(
                """INSERT INTO context_facts
                (id, content, category, embedding, updated_at, subject, confidence, status,
                 source_path, source_hash, source_mtime, evidence, observed_at,
                 valid_from, valid_until, dates_checked, about, confirmed)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    fact_id,
                    content,
                    category,
                    emb_json,
                    now,
                    subject,
                    confidence,
                    status,
                    source_path,
                    source_hash,
                    source_mtime,
                    evidence,
                    observed_at or now,
                    *dates,
                    int(dates_checked),
                    about,
                    int(confirmed),
                ),
            )
            # Retention: keep the store (and every scan over it) bounded, giving
            # up superseded rows first, then the least defining topics, and only
            # then the oldest. See _TOPIC_RETENTION_RANK for why recency alone was
            # the wrong rule.
            conn.execute(
                f"DELETE FROM context_facts WHERE id NOT IN ("  # noqa: S608 - built from module constants
                f"  SELECT id FROM context_facts"
                f"  ORDER BY (status = '{_STATUS_ACTIVE}') DESC, {_retention_rank_sql()} ASC,"
                f"           updated_at DESC"
                f"  LIMIT ?)",
                (_MAX_FACTS_STORED,),
            )
            return True, fact_id

    def _count_sync(self, category: str | None = None) -> int:
        with open_db_connection(self._db_path) as conn:
            if category:
                return conn.execute("SELECT COUNT(*) FROM context_facts WHERE category = ?", (category,)).fetchone()[0]
            return conn.execute("SELECT COUNT(*) FROM context_facts").fetchone()[0]

    def _all_facts_sync(self, category: str | None) -> list[dict]:
        columns = (
            "id, content, category, subject, about, confidence, status, updated_at, valid_from, valid_until, "
            "confirmed, source_path"
        )
        with open_db_connection(self._db_path) as conn:
            if category:
                rows = conn.execute(
                    f"SELECT {columns} FROM context_facts WHERE category = ? ORDER BY updated_at DESC",  # noqa: S608
                    (category,),
                ).fetchall()
            else:
                rows = conn.execute(f"SELECT {columns} FROM context_facts ORDER BY updated_at DESC").fetchall()  # noqa: S608
        today = _today()
        return [{**dict(r), "ended": bool(r["valid_until"] and r["valid_until"] < today)} for r in rows]
