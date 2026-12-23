"""Learned approval memory - remembers how the user decided past approval cards.

This is the "based on previous data" substrate for autonomous mode: every time the
user approves or rejects an action, the decision is recorded against a fingerprint
of that action (the agent plus a normalized signature of the command / edit). When
a matching action comes up again, north can replay the user's own prior decision
instead of asking - so the more you use it, the less it interrupts you.

Persisted in the one ``decisions`` table (#32), which this class writes: every
decision of yours is one row, with the card it came from and your reason. Cached
in memory for fast lookups on the approval hot path. Only *your* decisions are replayed; a
decision north took for you is derived, not new signal.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from approval.coverage import CoverageRules
from approval.decisions import DECISION_VECTORS, card_summary, ensure_decisions_table
from approval.models import ApprovalDecision, DecidedBy
from approval.models import action_fingerprint as _fingerprint
from utils.db import open_db_connection
from utils.math import cosine_similarity
from utils.secrets import redact
from utils.text import STOPWORDS
from utils.vector_space import ensure_vector_space

if TYPE_CHECKING:
    from collections.abc import Callable

    from approval.models import Card
    from inference.models import EmbedFn

logger = logging.getLogger(__name__)

_REPLAYABLE = (ApprovalDecision.APPROVED, ApprovalDecision.REJECTED)
# A practice question from the meter (approval.readiness). Your answer says what you like; it is not a
# decision on anything north is about to do, so it never covers an action (approval.decider).
PRACTICE_SOURCE = "readiness_check"
_REPLAYABLE_ROWS = "fingerprint != '' AND decided_by = 'you' AND decision IN ('approved', 'rejected')"
# Your latest approve/reject for each action: what replay answers with.
_LATEST_REPLAYABLE = f"SELECT MAX(id) AS id, COUNT(*) AS n FROM decisions WHERE {_REPLAYABLE_ROWS} GROUP BY fingerprint"
# The same as it stood before one decision: only what north knew then.
_LATEST_REPLAYABLE_BEFORE = (
    f"SELECT MAX(id) AS id, COUNT(*) AS n FROM decisions WHERE {_REPLAYABLE_ROWS} AND id < ? GROUP BY fingerprint"
)
_NO_LIMIT = 2**62  # an id no decision reaches
# One decision as the memory decider reads it. ``text`` is the whole card; a row stored before
# the card was kept has its title, and only without one the signature, which is cut in the
# middle and so can say the opposite of the card.
_DECISION_COLUMNS = (
    "d.id, d.fingerprint, d.decision, d.chosen_option, d.decided_at, d.flow, d.reason, d.edited_fields, d.card_source, "
    "COALESCE(NULLIF(d.summary, ''), NULLIF(d.title, ''), d.signature) AS text"
)
# Not your answers to north's questions about a rule: the rule itself is what counts, and once you remove it
# "Yes, always allow it" must not go on speaking for you.
_YOUR_ANSWERS = (
    "d.decided_by = 'you' AND d.decision = 'answered' AND d.chosen_option != '' "
    "AND d.card_source NOT IN ('standing_rule', 'standing_rule_digest')"
)
# How much of a text goes to the embedding model: the start of a card says what it asks.
_EMBED_CHARS = 2000
_WORD_RE = re.compile(r"[a-z0-9]+")

_META_SCHEMA = """
CREATE TABLE IF NOT EXISTS approval_memory_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""

# Marks the one-time removal of decisions keyed by the old prefix fingerprint.
_PREFIX_PURGE_KEY = "prefix_fingerprints_dropped"


def _drop_prefix_fingerprints(conn: Any) -> None:
    """Delete decisions recorded under the 80-character prefix fingerprint, once.

    Those rows cannot be re-keyed: the fingerprint is a hash, and the full text
    it should have covered was never stored. Leaving them would be worse than
    dropping them - they would sit in the cockpit looking like remembered
    decisions while never matching anything again, and any one of them might be
    a collision that recorded a verdict the user never gave for that action.

    So they go, loudly. The cost is being asked again about actions already
    decided; the alternative is trusting verdicts that may not be theirs.
    """
    if conn.execute("SELECT 1 FROM approval_memory_meta WHERE key = ?", (_PREFIX_PURGE_KEY,)).fetchone():
        return
    dropped = conn.execute("DELETE FROM approval_decisions").rowcount if _has_old_table(conn) else 0
    conn.execute("INSERT INTO approval_memory_meta(key, value) VALUES (?, '1')", (_PREFIX_PURGE_KEY,))
    if dropped:
        logger.info(
            "ApprovalMemory: dropped %d learned decision(s) keyed by the old 80-character prefix "
            "fingerprint - it could not tell two actions with a long shared prefix apart. "
            "north will ask about those actions again.",
            dropped,
        )


# Marks the one-time removal of decisions keyed by the card's message text.
_MESSAGE_KEY_PURGE_KEY = "message_keyed_decisions_dropped"


def _drop_message_keyed_decisions(conn: Any) -> None:
    """Delete decisions recorded under the card's message text, once.

    Since 64789a2 the policy recalls a decision by the action's identity
    (`Action.describe()`), while the orchestrator kept recording it by the
    card's message - so no decision recorded since has ever been replayed, and
    none recorded before it matches the new key either. The message behind each
    fingerprint was never stored in full, so the rows cannot be re-keyed; they
    would only sit on the Memory page looking learned while never firing.
    """
    if conn.execute("SELECT 1 FROM approval_memory_meta WHERE key = ?", (_MESSAGE_KEY_PURGE_KEY,)).fetchone():
        return
    dropped = conn.execute("DELETE FROM approval_decisions").rowcount if _has_old_table(conn) else 0
    conn.execute("INSERT INTO approval_memory_meta(key, value) VALUES (?, '1')", (_MESSAGE_KEY_PURGE_KEY,))
    if dropped:
        logger.info(
            "ApprovalMemory: dropped %d learned decision(s) keyed by the card's message text - "
            "they were never matched by the policy's action key. north will ask about those "
            "actions again and remember the answer correctly.",
            dropped,
        )


# Marks the one-time withdrawal of decisions keyed by the normalized action.
_NORMALIZED_KEY_PURGE_KEY = "normalized_fingerprints_dropped"


def _drop_normalized_fingerprints(conn: Any) -> None:
    """Stop replaying decisions recorded under the old, normalized identity, once.

    That identity lowercased the action and dropped its backticks, so a yes to a
    write to `Report.txt` replayed for `report.txt`, and a yes to `echo touch f`
    for `` echo `touch f` ``. It also left out the repository and the content, so
    a yes in one repository replayed in another. The fingerprints cannot be
    re-keyed: the exact action was never stored. The rows stay (they are still
    what you decided, and flows learn from them) but no longer replay; north asks
    again and remembers the exact action.
    """
    if conn.execute("SELECT 1 FROM approval_memory_meta WHERE key = ?", (_NORMALIZED_KEY_PURGE_KEY,)).fetchone():
        return
    withdrawn = conn.execute("UPDATE decisions SET fingerprint = '' WHERE fingerprint != ''").rowcount
    conn.execute("INSERT INTO approval_memory_meta(key, value) VALUES (?, '1')", (_NORMALIZED_KEY_PURGE_KEY,))
    if withdrawn:
        logger.info(
            "ApprovalMemory: %d remembered decision(s) were keyed by a normalized action that could "
            "match other files, commands or repositories. north will ask about those actions again.",
            withdrawn,
        )


def _has_old_table(conn: Any) -> bool:
    """Whether the pre-#32 replay table is still here, not yet merged into `decisions`."""
    return bool(
        conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'approval_decisions'").fetchone()
    )


_FENCE_RE = re.compile(r"```[a-z]*")
_WS_RE = re.compile(r"\s+")
# How much of the action text is shown as its label in the cockpit. Display
# only - identity is the whole message (see `_fingerprint`).
_DISPLAY_SIGNATURE_CHARS = 80


def _normalize(message: str) -> str:
    """The action text with formatting noise removed. Not truncated."""
    text = _FENCE_RE.sub(" ", message or "").strip()
    return _WS_RE.sub(" ", text)


def _display_signature(message: str) -> str:
    """A short label for the cockpit's list of remembered decisions: its start and its end.

    Cut at the end, nine writes in one folder all read "write_file file_edit
    path=/tmp/claude-0/-home-user-north/17e1ae8d-673e-5f46-9673": the file name,
    which tells them apart, was what was cut.
    """
    text = _normalize(message)
    if len(text) <= _DISPLAY_SIGNATURE_CHARS:
        return text
    keep = _DISPLAY_SIGNATURE_CHARS - 1
    return f"{text[: keep // 2]}…{text[-(keep - keep // 2) :]}"


def _latest_of_each_text(rows: list[Any]) -> list[dict[str, object]]:
    """*rows* with one row for each text and decision: the latest. Three yeses to one card are one thing to read."""
    latest: dict[tuple[str, str, str], dict[str, object]] = {}
    for row in sorted((dict(row) for row in rows), key=lambda row: row["id"]):
        latest[(str(row["text"]), str(row["decision"]), str(row["chosen_option"]))] = row
    return list(latest.values())


def _words(text: str) -> frozenset[str]:
    return frozenset(word for word in _WORD_RE.findall(text.lower()) if word not in STOPWORDS)


def _text_hash(text: str) -> str:
    return hashlib.sha256(text[:_EMBED_CHARS].encode()).hexdigest()


class ApprovalMemory:
    """Records every decision of yours, and recalls your past approve/reject by action fingerprint."""

    def __init__(
        self,
        db_path: Path,
        *,
        embed_fn: EmbedFn | None = None,
        embedding_model: str = "",
        flow_of: Callable[[str], str] | None = None,
    ) -> None:
        self._db_path = db_path
        # Makes the vectors `matching` compares by meaning; without it, shared words rank.
        self._embed_fn = embed_fn
        # The flow a task id ran for, '' for none: stored with each decision.
        self._flow_of = flow_of
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with open_db_connection(self._db_path) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(_META_SCHEMA)
            # The one-time purges run on the old table, before its rows move.
            _drop_prefix_fingerprints(conn)
            _drop_message_keyed_decisions(conn)
            ensure_decisions_table(conn)
            _drop_normalized_fingerprints(conn)
            # The one agent was called "general"; it is north. Past decisions are
            # offered to the memory decider by agent, so they follow the name.
            conn.execute("UPDATE decisions SET agent = 'north' WHERE agent = 'general'")
        # A vector from another embedding model cannot be compared: a change of model clears them.
        ensure_vector_space(self._db_path, embedding_model, (DECISION_VECTORS,))
        # What your answers cover beyond the action you gave them to (approval.coverage).
        self.rules = CoverageRules(self._db_path, flow_of)
        # fingerprint -> decision, loaded lazily and kept in sync on record().
        self._cache: dict[str, str] | None = None

    @property
    def db_path(self) -> Path:
        """The database your decisions are in, for the stores that sit beside them."""
        return self._db_path

    def _ensure_cache(self) -> dict[str, str]:
        if self._cache is None:
            with open_db_connection(self._db_path) as conn:
                rows = conn.execute(
                    f"SELECT d.fingerprint, d.decision FROM decisions d JOIN ({_LATEST_REPLAYABLE}) l ON d.id = l.id"
                ).fetchall()
            self._cache = {r["fingerprint"]: r["decision"] for r in rows}
        return self._cache

    def recall(self, agent: str, message: str) -> str | None:
        """Return the user's prior decision ('approved'/'rejected') for this action, or None."""
        return self._ensure_cache().get(_fingerprint(agent, message))

    def latest(self, agent: str, message: str) -> str | None:
        """Your latest decision of any kind for this action, replayable or not, or None."""
        try:
            with open_db_connection(self._db_path) as conn:
                row = conn.execute(
                    "SELECT decision FROM decisions WHERE fingerprint = ? AND decided_by = 'you' "
                    "ORDER BY id DESC LIMIT 1",
                    (_fingerprint(agent, message),),
                ).fetchone()
        except Exception:
            logger.warning("ApprovalMemory: failed to read the latest decision", exc_info=True)
            return None
        return str(row["decision"]) if row else None

    def all_decisions(self) -> list[dict[str, object]]:
        """Every action north replays a decision for, with your latest answer, newest first.

        Autonomous mode replays these instead of asking, so they have to be
        readable: a rule you cannot see is one you cannot check before trusting
        it. ``signature`` is the normalized action the fingerprint was taken
        from, which is what makes a row mean something to a person; ``count`` is
        how many times you decided it. Each stands for that one action; what an answer
        covers beyond it is in `rules`.
        """
        try:
            with open_db_connection(self._db_path) as conn:
                rows = conn.execute(
                    "SELECT d.fingerprint, d.agent, d.signature, d.decision, l.n AS count, d.decided_at AS updated_at "
                    f"FROM decisions d JOIN ({_LATEST_REPLAYABLE}) l ON d.id = l.id ORDER BY d.id DESC"
                ).fetchall()
        except Exception:
            logger.warning("ApprovalMemory: failed to read decisions", exc_info=True)
            return []
        return [dict(row) for row in rows]

    def first_decisions(self) -> list[dict[str, Any]]:
        """Your approve or reject of each action, the first time you decided it, newest first.

        What the meter compares north's guesses with (approval.readiness). A repeat proves nothing, and a
        decision you withdrew is not used. The same card text counts once.
        """
        query = (
            f"SELECT {_DECISION_COLUMNS}, d.card_id, d.agent, d.kind, d.spends FROM decisions d "
            f"JOIN (SELECT MIN(id) AS id FROM decisions WHERE {_REPLAYABLE_ROWS} GROUP BY fingerprint) f "
            "ON d.id = f.id ORDER BY d.id"
        )
        with open_db_connection(self._db_path) as conn:
            rows = [dict(row) for row in conn.execute(query)]
        first: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            first.setdefault((row["agent"], row["text"]), row)
        return list(reversed(first.values()))

    def drop_practice(self, card_id: str) -> None:
        """Delete your answer to one practice question, which you took back."""
        with open_db_connection(self._db_path) as conn:
            conn.execute("DELETE FROM decisions WHERE card_id = ? AND card_source = ?", (card_id, PRACTICE_SOURCE))

    async def matching(
        self, query: str, agent: str, *, approvals: int, answers: int, before: int | None = None
    ) -> list[dict[str, object]]:
        """Your decisions that match *query* best, whatever their age: what the memory decider reads.

        Two kinds, each with its own limit. Your latest approve or reject of each of *agent*'s
        actions (with how many times you decided it): a yes to one agent's action says nothing
        about another's. And the questions you answered, from any agent: an answer says what
        you want, whichever card asked.

        North read only the newest of these, and compared nothing. An answer was gone from the
        list after five newer ones, so a flow asked the same question again (issue #133). Now
        the text of each is compared with *query* by meaning, and by shared words when no
        vector can be made. The same text is ranked once, by its latest decision.

        *before* reads only the decisions older than that one, by id.
        """
        try:
            found_approvals, found_answers = await asyncio.to_thread(self._candidates, agent, before or _NO_LIMIT)
        except Exception:
            logger.warning("ApprovalMemory: failed to read decisions on %s", agent, exc_info=True)
            return []
        rows = found_approvals + found_answers
        if not rows:
            return []
        scores = await self._scores(query, [str(row["text"]) for row in rows])
        score_of = {row["id"]: score for row, score in zip(rows, scores, strict=True)}

        def best(found: list[dict[str, object]], limit: int) -> list[dict[str, object]]:
            # The better match first; of two equal matches, the later decision.
            return sorted(found, key=lambda row: (score_of[row["id"]], row["id"]), reverse=True)[:limit]

        return best(found_approvals, approvals) + best(found_answers, answers)

    def _candidates(self, agent: str, before: int) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        """Your latest approve or reject of each of *agent*'s actions, and your answers to any agent's questions."""
        with open_db_connection(self._db_path) as conn:
            approvals = conn.execute(
                f"SELECT {_DECISION_COLUMNS}, l.n AS count "
                f"FROM decisions d JOIN ({_LATEST_REPLAYABLE_BEFORE}) l ON d.id = l.id WHERE d.agent = ?",
                (before, agent),
            ).fetchall()
            # An answer stored before the whole card was kept has only the card's title, such as
            # "North - Question". It says nothing of what was asked, and it matched every question
            # by those words, so it is not compared.
            answers = conn.execute(
                f"SELECT {_DECISION_COLUMNS}, 1 AS count FROM decisions d "
                f"WHERE {_YOUR_ANSWERS} AND d.summary != '' AND d.id < ?",
                (before,),
            ).fetchall()
        return _latest_of_each_text(approvals), _latest_of_each_text(answers)

    async def _scores(self, query: str, texts: list[str]) -> list[float]:
        """How well each of *texts* matches *query*: by meaning, or by shared words when no vector can be made."""
        if self._embed_fn is not None:
            try:
                return await self._similarities(query, texts)
            except Exception:
                logger.warning("ApprovalMemory: no comparison by meaning - comparing by shared words", exc_info=True)
        wanted = _words(query)
        return [float(len(wanted & _words(text))) for text in texts]

    async def _similarities(self, query: str, texts: list[str]) -> list[float]:
        """The cosine similarity of *query* to each of *texts*. A text is embedded once, then kept by its hash."""
        assert self._embed_fn is not None
        hashes = [_text_hash(text) for text in texts]
        known = await asyncio.to_thread(self._read_vectors)
        missing = {key: text for key, text in zip(hashes, texts, strict=True) if key not in known}
        vectors = await self._embed_fn([query[:_EMBED_CHARS], *(text[:_EMBED_CHARS] for text in missing.values())])
        if len(vectors) != len(missing) + 1 or not vectors[0]:
            raise ValueError("the embedding model returned no vector")
        made = dict(zip(missing, vectors[1:], strict=True))
        if made:
            await asyncio.to_thread(self._write_vectors, made)
        known.update(made)
        about = vectors[0]
        # A vector of another length came from another model: it matches nothing.
        return [cosine_similarity(about, known[key]) if len(known[key]) == len(about) else 0.0 for key in hashes]

    def _read_vectors(self) -> dict[str, list[float]]:
        with open_db_connection(self._db_path) as conn:
            rows = conn.execute(f"SELECT text_hash, embedding FROM {DECISION_VECTORS}").fetchall()
        return {row["text_hash"]: json.loads(row["embedding"]) for row in rows}

    def _write_vectors(self, vectors: dict[str, list[float]]) -> None:
        with open_db_connection(self._db_path) as conn:
            conn.executemany(
                f"INSERT OR REPLACE INTO {DECISION_VECTORS} (text_hash, embedding) VALUES (?, ?)",
                [(key, json.dumps(vector)) for key, vector in vectors.items()],
            )

    def answers(self, limit: int, *, before: int | None = None) -> list[dict[str, object]]:
        """Your answers to questions from any agent, newest first, in the shape of `matching`.

        An answer says what you want, whichever card asked. Your "Approve all 10" was on
        north's card, but each invitation was a browser action, so the decider read only
        the browser's rows and asked you again in the middle of the batch (2026-11-23).
        The decider reads these besides the answers that match: an answer you gave a minute
        ago in the same run counts, whatever its words.
        """
        query = (
            f"SELECT {_DECISION_COLUMNS}, 1 AS count FROM decisions d WHERE {_YOUR_ANSWERS} AND d.id < ? "
            "ORDER BY d.id DESC LIMIT ?"
        )
        try:
            with open_db_connection(self._db_path) as conn:
                rows = conn.execute(query, (before or _NO_LIMIT, limit)).fetchall()
        except Exception:
            logger.warning("ApprovalMemory: failed to read your answers", exc_info=True)
            return []
        return [dict(row) for row in rows]

    def forget(self, fingerprint: str) -> bool:
        """Stop replaying one action's decision. True when there was one.

        The counterpart to recording. A decision that cannot be withdrawn is not
        consent. The rows stay - they are still what you decided, and flows
        learn from them - but they no longer carry the action's fingerprint, so
        north asks about that action again. A rule you made from it is its own row,
        withdrawn on its own (`rules`).
        """
        try:
            with open_db_connection(self._db_path) as conn:
                removed = conn.execute(
                    "UPDATE decisions SET fingerprint = '' WHERE fingerprint = ?", (fingerprint,)
                ).rowcount
        except Exception:
            logger.warning("ApprovalMemory: failed to forget %s", fingerprint, exc_info=True)
            return False
        if removed:
            self._ensure_cache().pop(fingerprint, None)
        return bool(removed)

    def forget_cards_titled(self, title: str) -> int:
        """Stop replaying the decisions you made on cards titled *title*; returns how many.

        For a thing that is gone, such as a deleted flow, whose cards all carry
        its name in their title. Like `forget`, the rows stay. Only these rows
        lose their fingerprint, so an action you also decided elsewhere still
        replays that other decision.
        """
        try:
            with open_db_connection(self._db_path) as conn:
                removed = conn.execute(
                    "UPDATE decisions SET fingerprint = '' WHERE title = ? AND fingerprint != ''", (title,)
                ).rowcount
        except Exception:
            logger.warning("ApprovalMemory: failed to forget cards titled %r", title, exc_info=True)
            return 0
        if removed:
            self._cache = None  # reloaded from the rows that still replay
        return removed

    def add_reason(self, card_id: str, reason: str) -> None:
        """Add why you said no, given after the no itself, to the decision on *card_id*."""
        with open_db_connection(self._db_path) as conn:
            conn.execute(
                "UPDATE decisions SET reason = ? WHERE card_id = ? AND decided_by = 'you' AND reason = ''",
                (redact(reason), card_id),
            )

    def _flow_for(self, card: Card | None) -> str:
        """The flow whose run raised *card*; '' for a chat, other work, or when nothing can tell."""
        if card is None or self._flow_of is None or not card.task_id:
            return ""
        try:
            return self._flow_of(card.task_id)
        except Exception:
            logger.warning("ApprovalMemory: could not find the flow of task %s", card.task_id, exc_info=True)
            return ""

    def record(
        self,
        agent: str,
        message: str,
        decision: str,
        *,
        card: Card | None = None,
        chosen_option: str = "",
        reason: str = "",
        edited_fields: list[str] | None = None,
        decided_by: str = DecidedBy.YOU,
    ) -> None:
        """Persist one decision as one row. The latest approve/reject for an action is what replays.

        *message* is the action's identity (`Action.describe()`, or a card's fingerprint of it);
        "" when the decision is not about an action, such as an answered question, which is
        then recorded but never replayed.
        """
        fp = _fingerprint(agent, message) if message else ""
        label = card.action_label if card and card.action_label else message
        try:
            with open_db_connection(self._db_path) as conn:
                conn.execute(
                    "INSERT INTO decisions (card_id, fingerprint, agent, signature, decision, chosen_option, reason, "
                    "decided_by, card_source, title, summary, edited_fields, decided_at, flow, kind, spends) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        card.id if card else "",
                        fp,
                        agent,
                        _display_signature(redact(label)),
                        decision,
                        chosen_option,
                        redact(reason),
                        decided_by,
                        card.source if card else "",
                        card.title if card else "",
                        # The whole card, for every decision: the memory decider reads what you
                        # decided from it, and the 80-character signature is a label only.
                        card_summary(card) if card else "",
                        json.dumps(edited_fields or []),
                        datetime.now(UTC).isoformat(),
                        self._flow_for(card),
                        card.kind_of if card else "",
                        bool(card and card.spends_money),
                    ),
                )
        except Exception:
            # Never fail a decision because recording it failed. The decision is
            # what the user asked for; this is bookkeeping about it.
            logger.warning("ApprovalMemory: failed to record decision for agent %s", agent, exc_info=True)
            return
        if fp and decided_by == DecidedBy.YOU and decision in _REPLAYABLE:
            self._ensure_cache()[fp] = decision
