"""Episodic memory: per-task summaries with embedding-based retrieval.

After a task reaches a terminal state (success, failed, or cancelled) an
episode is recorded here, one row per task. Before each agent run the memory
gateway queries this store for the top-k most semantically similar past
episodes and injects them as context, so north avoids repeating past mistakes
and re-asking settled questions. A recalled episode starts with the day it was
written, so an old note reads as old. Failed and cancelled episodes are labelled
on retrieval so they read as cautionary, not as a template to copy.

Retrieval merges a meaning ranking and a word ranking by rank (utils/search.py),
lifts newer notes a little, and drops near copies. Without the embed function
(tests, offline mode) the word ranking alone answers.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

from inference.models import EmbedFn
from utils.db import open_db_connection
from utils.ids import generate_id
from utils.search import RRF_K, any_word_query, build_word_index, diverse, reciprocal_rank_fusion
from utils.time import local_timezone, localnow
from utils.vector_space import ensure_vector_space_reembed

logger = logging.getLogger(__name__)

# Episodes are pruned on write only by age: rows older than the retention window
# are deleted. There is no row-count cap for now (uncapped), so a full year of
# task history is retained and searched. The cosine scan is over all kept rows.
_RETENTION_DAYS = 365  # episodes older than this (1-year window) are pruned on write

# "partial" is a task that finished but did not fully do what was asked. It is
# kept for recall - knowing an approach half-worked is useful - but it is not a
# success, so `list_successful` will not offer it to the skill distiller as an
# exemplar to learn a procedure from.
_VALID_OUTCOMES = frozenset({"success", "partial", "failed", "cancelled"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS episodes (
    id         TEXT    PRIMARY KEY,
    task_id    TEXT,
    domain     TEXT    NOT NULL,
    outcome    TEXT    NOT NULL DEFAULT 'success',
    summary    TEXT    NOT NULL,
    embedding  TEXT,
    timestamp  TEXT    NOT NULL,
    updated_at TEXT,
    project_id TEXT NOT NULL DEFAULT '',
    workspace_id TEXT NOT NULL DEFAULT ''
)
"""

_SCHEMA_INDEX = "CREATE INDEX IF NOT EXISTS idx_episodes_domain ON episodes (domain)"
# Non-unique: supports the per-task upsert (delete-then-insert) and the
# consolidator's per-task lookups without failing on any legacy duplicate rows.
_SCHEMA_TASK_INDEX = "CREATE INDEX IF NOT EXISTS idx_episodes_task ON episodes (task_id)"

# Columns added after v1; _migrate() backfills them on existing databases.
_ADDED_COLUMNS: dict[str, str] = {
    "outcome": "TEXT NOT NULL DEFAULT 'success'",
    "updated_at": "TEXT",
    "project_id": "TEXT NOT NULL DEFAULT ''",
    "workspace_id": "TEXT NOT NULL DEFAULT ''",
}


_OUTCOME_TAGS = {"failed": "[FAILED] ", "cancelled": "[CANCELLED] ", "partial": "[PARTIAL] "}


def _label(summary: str, outcome: str, timestamp: str | None, today: date | None = None) -> str:
    """The note as a task reads it: the day it was written, then a tag for a non-success.

    The day: without it a note from October reads like one from today, so the
    model cannot tell an old state from the current one. LongMemEval (Wu et
    al., ICLR 2025) found time stamps on memories improve time questions by
    7-11%. The day is in the zone set on the Settings page; the year shows only
    when it is not this year (*today*, which defaults to now there).

    The tag: a failed past attempt injected as plain context invites the model
    to repeat it; the tag makes it an avoid-this signal instead.
    """
    text = _OUTCOME_TAGS.get(outcome, "") + summary
    written = _written_at(timestamp)
    if written is None:
        return text
    day = written.astimezone(local_timezone()).date()
    shown = f"{day:%b} {day.day}"
    if day.year != (today or localnow().date()).year:
        shown += f", {day.year}"
    return f"{shown}: {text}"


def _written_at(timestamp: str | None) -> datetime | None:
    """When a note was written, as an aware time; None when the stored text is not a time."""
    try:
        written = datetime.fromisoformat(timestamp) if timestamp else None
    except (TypeError, ValueError):
        return None
    if written is not None and written.tzinfo is None:
        written = written.replace(tzinfo=UTC)  # record() writes UTC
    return written


# The cosine a note needs to enter by meaning, kept from before this search. With
# BAAI/bge-small-en-v1.5 nearly every note clears it, so the meaning list is in
# practice the _FUSION_POOL nearest notes.
_MEANING_FLOOR = 0.3
# Candidates each ranking gives to the merge.
_FUSION_POOL = 50
# Recency in the style of Generative Agents (Park et al., 2023): an exponential
# decay added to relevance. Their half-life is about 6 hours, for one simulated
# day; north's notes span a year, and a fix from last month is still the current
# state of most things, so the half-life is 30 days. The weight is small next to
# relevance (0..1, see _relevance): a note from today against one from 30 days
# ago gets 0.05 more, about three rank places in both rankings, so a newer note
# wins a near tie and never beats a clearly better match.
_RECENCY_HALF_LIFE_DAYS = 30.0
_RECENCY_WEIGHT = 0.1
# Added to a note from the caller's own workspace. It is more than relevance plus
# recency can reach (1.1) and more than the selection's redundancy term can take
# away, so such a note still comes before any other, as it did before.
_WORKSPACE_TIER = 2.0


class _Scope(NamedTuple):
    """Which episodes a search may return: domains and project are filters, the workspace is a preference."""

    domains: frozenset[str] | None
    project_id: str
    workspace_id: str

    def sql(self, alias: str) -> tuple[str, list[str]]:
        """`AND ...` clauses for the filters, with columns prefixed by *alias*, and their values."""
        clauses, values = "", []
        if self.domains is not None:
            clauses += f" AND {alias}domain IN ({','.join('?' * len(self.domains))})"
            values += sorted(self.domains)
        if self.project_id:
            clauses += f" AND {alias}project_id = ?"
            values.append(self.project_id)
        return clauses, values


def _relevance(fused: dict[str, float], rankings: int) -> dict[str, float]:
    """RRF scores on the 0..1 scale recency and redundancy are on: 1.0 is first in each of the *rankings*.

    A fixed scale, not min-max over the candidates: with two candidates min-max
    turns the gap between rank 1 and rank 2 into 1.0 against 0.0, and then no
    recency weight could ever break a near tie.
    """
    best = rankings / (RRF_K + 1)
    return {i: s / best for i, s in fused.items()}


def _recency(timestamp: str, now: datetime) -> float:
    """1.0 for a note written now, halving every _RECENCY_HALF_LIFE_DAYS; 0 for an unreadable time."""
    written = _written_at(timestamp)
    if written is None:
        return 0.0
    age_days = max((now - written).total_seconds(), 0.0) / 86_400
    return 0.5 ** (age_days / _RECENCY_HALF_LIFE_DAYS)


def _vector(emb_json: str | None) -> list[float]:
    try:
        vector = json.loads(emb_json) if emb_json else []
    except (json.JSONDecodeError, ValueError):
        return []
    return vector if isinstance(vector, list) else []


class EpisodicStore:
    """Stores and retrieves per-task episodic summaries."""

    def __init__(self, db_path: Path, embed_fn: EmbedFn | None = None, embedding_model: str = "") -> None:
        self._db_path = db_path
        self._embed_fn = embed_fn
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with open_db_connection(self._db_path) as conn:
            conn.execute(_SCHEMA)
            conn.execute(_SCHEMA_INDEX)
            conn.execute(_SCHEMA_TASK_INDEX)
            self._migrate(conn)
            with contextlib.suppress(sqlite3.OperationalError):  # no FTS5: search by meaning alone
                build_word_index(conn, "episodes", "summary")
        # An episode is a record of something that happened; it cannot be rebuilt
        # from anything on disk, so a model change clears its vector and keeps the
        # summary. Search already finds it by its words without one.
        ensure_vector_space_reembed(self._db_path, embedding_model, (("episodes", "embedding"),))

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Add columns introduced after v1 to a pre-existing episodes table.

        CREATE TABLE IF NOT EXISTS does not alter an existing table, so older
        databases miss `outcome`/`updated_at`; add any that are absent.
        """
        existing = {row[1] for row in conn.execute("PRAGMA table_info(episodes)")}
        for column, decl in _ADDED_COLUMNS.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE episodes ADD COLUMN {column} {decl}")

    async def record(
        self,
        task_id: str,
        domain: str,
        summary: str,
        outcome: str = "success",
        project_id: str = "",
        workspace_id: str = "",
    ) -> None:
        """Upsert one episode per task (success, failed, or cancelled) and prune old rows.

        Re-recording the same `task_id` replaces the prior row, so a task that
        was retried or moved from running to a terminal state keeps a single,
        current episode.
        """
        if outcome not in _VALID_OUTCOMES:
            outcome = "success"
        embedding: list[float] | None = None
        if self._embed_fn is not None:
            try:
                vecs = await self._embed_fn([summary])
                embedding = vecs[0] if vecs else None
            except Exception:
                logger.debug("EpisodicStore: embed failed for task %s", task_id)
        now = datetime.now(UTC).isoformat()
        emb_json = json.dumps(embedding) if embedding is not None else None
        await asyncio.to_thread(
            self._upsert_and_prune_sync,
            generate_id(),
            task_id,
            domain,
            outcome,
            summary,
            emb_json,
            now,
            project_id,
            workspace_id,
        )

    async def search(
        self,
        query: str,
        max_results: int = 3,
        allowed_domains: frozenset[str] | None = None,
        project_id: str = "",
        workspace_id: str = "",
    ) -> list[str]:
        """Return the most relevant past episode summaries for *query*."""
        found = await self.search_with_ids(query, max_results, allowed_domains, project_id, workspace_id)
        return [text for _, text in found]

    async def search_with_ids(
        self,
        query: str,
        max_results: int = 3,
        allowed_domains: frozenset[str] | None = None,
        project_id: str = "",
        workspace_id: str = "",
    ) -> list[tuple[str, str]]:
        """Return (episode id, labelled summary) pairs of the most relevant past episodes for *query*.

        When *allowed_domains* is given, only episodes from those domains are
        considered, so a caller never receives another domain's task history;
        *project_id* narrows them to one project. The meaning ranking (sqlite-vec)
        and the word ranking (FTS5) are merged by rank; a newer note gets a small
        lift (_RECENCY_WEIGHT); and the notes are chosen by maximal marginal
        relevance, so three tries at one task do not fill all three places.
        Without an embedding the word ranking alone answers.
        """
        if allowed_domains is not None and not allowed_domains:
            return []
        qvec: list[float] = []
        if self._embed_fn is not None:
            try:
                vectors = await self._embed_fn([query])
                qvec = vectors[0] if vectors and vectors[0] else []
            except Exception:
                logger.debug("EpisodicStore: query embed failed - using the words alone", exc_info=True)
        return await asyncio.to_thread(
            self._search_sync, query, qvec, max_results, _Scope(allowed_domains, project_id, workspace_id)
        )

    def _search_sync(self, query: str, qvec: list[float], max_results: int, scope: _Scope) -> list[tuple[str, str]]:
        meaning = self._meaning_ranking_sync(qvec, scope) if qvec else []
        words = self._word_ranking_sync(query, scope)
        fused = reciprocal_rank_fusion(meaning, words)
        if not fused:
            return []
        rows = self._rows_sync(list(fused))
        scores = _relevance(fused, sum(1 for ranking in (meaning, words) if ranking))
        now = datetime.now(UTC)
        for episode_id, row in rows.items():
            scores[episode_id] += _RECENCY_WEIGHT * _recency(row["timestamp"], now)
            if scope.workspace_id and row["workspace_id"] == scope.workspace_id:
                scores[episode_id] += _WORKSPACE_TIER
        vectors = {episode_id: _vector(row["embedding"]) for episode_id, row in rows.items()}
        chosen = diverse({i: s for i, s in scores.items() if i in rows}, vectors, max_results)
        return [
            (i, _label(rows[i]["summary"], rows[i]["outcome"] or "success", rows[i]["timestamp"]))
            for i in chosen
            if rows[i]["summary"]
        ]

    def _meaning_ranking_sync(self, qvec: list[float], scope: _Scope) -> list[str]:
        """Ids of the episodes above _MEANING_FLOOR, best first; [] when sqlite-vec is unavailable."""
        where, values = scope.sql("")
        sql = (
            "SELECT id FROM (SELECT id, 1.0 - vec_distance_cosine(embedding, ?) AS similarity FROM episodes "
            "WHERE embedding IS NOT NULL AND embedding != '' AND embedding != '[]' "
            f"AND vec_length(embedding) = ?{where}) WHERE similarity > ? ORDER BY similarity DESC LIMIT ?"
        )
        params = [json.dumps(qvec), len(qvec), *values, _MEANING_FLOOR, _FUSION_POOL]
        try:
            with open_db_connection(self._db_path) as conn:
                rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            logger.warning("EpisodicStore: meaning search unavailable - using the words alone", exc_info=True)
            return []
        return [r["id"] for r in rows]

    def _word_ranking_sync(self, query: str, scope: _Scope) -> list[str]:
        """Ids of the episodes whose summary holds a word of *query*, best bm25 first; [] without FTS5."""
        match = any_word_query(query)
        if not match:
            return []
        where, values = scope.sql("e.")
        try:
            with open_db_connection(self._db_path) as conn:
                rows = conn.execute(
                    "SELECT e.id FROM episodes_fts JOIN episodes e ON e.rowid = episodes_fts.rowid "
                    f"WHERE episodes_fts MATCH ?{where} ORDER BY episodes_fts.rank LIMIT ?",
                    (match, *values, _FUSION_POOL),
                ).fetchall()
        except sqlite3.OperationalError:
            logger.warning("EpisodicStore: word search unavailable - using the meaning alone", exc_info=True)
            return []
        return [r["id"] for r in rows]

    def _rows_sync(self, episode_ids: list[str]) -> dict[str, Any]:
        with open_db_connection(self._db_path) as conn:
            rows = conn.execute(
                "SELECT id, summary, outcome, workspace_id, timestamp, embedding FROM episodes "
                f"WHERE id IN ({','.join('?' * len(episode_ids))})",  # noqa: S608 - placeholders only
                episode_ids,
            ).fetchall()
        return {r["id"]: r for r in rows}

    # ------------------------------------------------------------------ #

    async def list_successful(self, domains: frozenset[str]) -> list[tuple[str, str, list[float] | None]]:
        """Return ``(task_id, summary, embedding)`` for successful episodes in *domains*.

        Used by the skill distiller to find recurring successful patterns worth
        turning into a reusable skill. Embeddings are parsed back from JSON;
        episodes stored without one (embed unavailable at record time) yield None.
        """
        rows = await asyncio.to_thread(self._load_successful_sync, domains)
        result: list[tuple[str, str, list[float] | None]] = []
        for task_id, summary, emb_json in rows:
            embedding: list[float] | None = None
            if emb_json:
                try:
                    embedding = json.loads(emb_json)
                except json.JSONDecodeError:
                    embedding = None
            result.append((task_id, summary, embedding))
        return result

    def _load_successful_sync(self, domains: frozenset[str]) -> list[tuple[str, str, str | None]]:
        if not domains:
            return []
        placeholders = ",".join("?" for _ in domains)
        sql = (
            f"SELECT task_id, summary, embedding FROM episodes "
            f"WHERE outcome = 'success' AND task_id IS NOT NULL AND domain IN ({placeholders})"
        )
        with open_db_connection(self._db_path) as conn:
            rows = conn.execute(sql, tuple(domains)).fetchall()
        return [(r["task_id"], r["summary"], r["embedding"]) for r in rows]

    def _upsert_and_prune_sync(
        self,
        ep_id: str,
        task_id: str,
        domain: str,
        outcome: str,
        summary: str,
        emb_json: str | None,
        now: str,
        project_id: str,
        workspace_id: str,
    ) -> None:
        """Replace any existing episode for this task, insert the new one, prune old rows.

        One episode per task_id: an earlier row for the same task (e.g. a prior
        attempt) is deleted first so retrying or moving to a terminal state does
        not accumulate duplicates. Pruning is by age only; the row count is
        uncapped for now.
        """
        with open_db_connection(self._db_path) as conn:
            if task_id:
                conn.execute("DELETE FROM episodes WHERE task_id = ?", (task_id,))
            conn.execute(
                "INSERT INTO episodes "
                "(id, task_id, domain, outcome, summary, embedding, timestamp, updated_at, project_id, workspace_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ep_id, task_id, domain, outcome, summary, emb_json, now, now, project_id, workspace_id),
            )
            cutoff = (datetime.now(UTC) - timedelta(days=_RETENTION_DAYS)).isoformat()
            conn.execute("DELETE FROM episodes WHERE timestamp < ?", (cutoff,))

    async def count(self, allowed_domains: frozenset[str] | None = None) -> int:
        """How many notes a search can find, in *allowed_domains* when given."""
        return await asyncio.to_thread(self._count_sync, allowed_domains)

    def _count_sync(self, allowed_domains: frozenset[str] | None) -> int:
        sql, params = "SELECT COUNT(*) FROM episodes", []
        if allowed_domains is not None:
            if not allowed_domains:
                return 0
            sql += f" WHERE domain IN ({','.join('?' for _ in allowed_domains)})"  # noqa: S608
            params = sorted(allowed_domains)
        with open_db_connection(self._db_path) as conn:
            return conn.execute(sql, params).fetchone()[0]

    async def recent(self, limit: int = 50) -> list[dict[str, object]]:
        """The newest episodes, without their vectors.

        For reading rather than for matching, so the embedding is left behind: it
        is several kilobytes per row and means nothing to a person.
        """
        return await asyncio.to_thread(self._recent_sync, limit)

    def _recent_sync(self, limit: int) -> list[dict[str, object]]:
        with open_db_connection(self._db_path) as conn:
            rows = conn.execute(
                "SELECT id, task_id, domain, outcome, summary, timestamp FROM episodes ORDER BY timestamp DESC LIMIT ?",
                (max(1, min(limit, 500)),),
            ).fetchall()
        return [dict(row) for row in rows]
