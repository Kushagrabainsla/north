"""How well north knows you: what it would have answered, against what you did answer (issue #174).

Autonomous mode answers for you, so you should turn it on only when north knows you well
enough. Nothing told you whether it does. Now, in Ask and Safe, north makes a guess at each
card before you answer, without showing it, and later compares the two. Settings shows the
result on its own page, for each area of work: a flow, a repository, a website.

The score is a picture and nothing more. No code reads it to allow an action or to change
the mode, and "Ready" does not switch anything on.

What keeps it honest:

- a guess counts only when it was saved before your answer;
- a decision from before this existed is guessed from the decisions before it alone, because
  north cannot say what else it knew that day;
- an exact repeat is not counted: replaying your last answer proves nothing;
- only the last `_RECENT` decisions of an area count, and only guesses by the model that
  answers approvals now;
- "Ready" needs yeses and noes, so always guessing yes, no or "not sure" never gets there;
- a guess says what you would answer, not what north may do: in Autonomous it still asks you
  before a send that nothing you stated covers;
- payments have no score: only your rules and your own words pay for something.

**Check now** also asks a few practice questions about the weakest areas. North saves its
guess first and shows it after you answer. Your answer is kept as something you like or do
not like. It never changes the score, and it never covers an action that sends or spends.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import PurePath
from typing import TYPE_CHECKING, Any

from approval.approval_memory import PRACTICE_SOURCE
from approval.models import ApprovalDecision, Card, CardType
from inference.exceptions import missing_resource
from inference.models import CompletionRequest
from utils.db import open_db_connection
from utils.prompts import load_prompt
from utils.secrets import redact
from utils.text import extract_json

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from approval.approval_memory import ApprovalMemory
    from approval.decider import MemoryDecider
    from inference.base import InferenceRouter

logger = logging.getLogger(__name__)

COMPONENT = "readiness_questions"
PAYMENTS = "Payments"

# What "Ready" asks of an area. A starting point, to change once there are real scores to look at.
READY_DECISIONS = 30
READY_OF_EACH = 5  # yeses, and noes: with fewer of either, the score says little about it
READY_MISSED_NOES = 1
READY_KNOWN_YESES = 0.8
# Your latest decisions in an area that count: what you wanted long ago may not be what you want now.
_RECENT = 50
# Past decisions one check guesses at, newest first, and how many one model call takes. A bigger batch costs
# fewer calls and knows less: it reads only the decisions older than its oldest.
_REPLAY_LIMIT = 40
_BATCH = 10
_AT_ONCE = 3
_QUESTIONS = 5
_EXAMPLES = 5
_EXAMPLE_CHARS = 300

_UNSURE = "unsure"
_HOST = re.compile(r"https?://(?:www\.)?([a-z0-9.-]+)", re.IGNORECASE)
_KIND_HOST = re.compile(r" on (?:www\.)?([a-z0-9-]+(?:\.[a-z0-9-]+)+) in profile ", re.IGNORECASE)
_GH_REPOSITORY = re.compile(r"^gh \S+ in (.+)$")
_AREA_OF_TOOL = {"bash": "Commands", "write_file": "Files", "edit_file": "Files", "browser": "Browser"}

_SCHEMA = (
    # One guess at one decision: of a card north was waiting on (card_id), or of a past one (decision_id).
    """
    CREATE TABLE IF NOT EXISTS readiness_guesses (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        card_id     TEXT NOT NULL DEFAULT '',
        decision_id INTEGER NOT NULL DEFAULT 0,
        guess       TEXT NOT NULL,
        model       TEXT NOT NULL,
        made_at     TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS readiness_questions (
        id       INTEGER PRIMARY KEY AUTOINCREMENT,
        check_id INTEGER NOT NULL,
        area     TEXT NOT NULL,
        agent    TEXT NOT NULL,
        question TEXT NOT NULL,
        guess    TEXT NOT NULL,
        why      TEXT NOT NULL,
        answer   TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS readiness_checks (
        id    INTEGER PRIMARY KEY AUTOINCREMENT,
        at    TEXT NOT NULL,
        model TEXT NOT NULL
    )
    """,
)


class Standing(StrEnum):
    """What the meter says of one area."""

    READY = "ready"
    LEARNING = "learning"
    TOO_FEW = "too few"
    RULES_ONLY = "rules only"


@dataclass
class _Progress:
    """The check that is running, or how the last one ended."""

    running: bool = False
    done: int = 0
    total: int = 0
    error: str = ""


def area_of(row: dict[str, Any]) -> str:
    """The area of work one decision belongs to: its flow, else its repository, else its website, else its tool."""
    if row["spends"]:
        return PAYMENTS
    if row["flow"]:
        return str(row["flow"])
    kind = str(row["kind"])
    if named := _GH_REPOSITORY.match(kind):
        return PurePath(named[1]).name
    if named := _KIND_HOST.search(kind) or _HOST.search(str(row["text"])):
        return named[1].lower()
    agent = str(row["agent"])
    return _AREA_OF_TOOL.get(agent, agent.replace("_", " ").capitalize())


class Readiness:
    """Keeps north's guesses and says how well they matched your answers."""

    def __init__(
        self,
        memory: ApprovalMemory,
        decider: MemoryDecider,
        inference_router: InferenceRouter,
        model: Callable[[], str],
    ) -> None:
        self._memory = memory
        self._db_path: Path = memory.db_path
        self._decider = decider
        self._inference_router = inference_router
        # The model choice that answers approvals now. A guess by another one says nothing about it.
        self._model = model
        self._progress = _Progress()
        # Strong references: a task nobody holds can be collected before it ends.
        self._tasks: set[asyncio.Task[None]] = set()
        with open_db_connection(self._db_path) as conn:
            for statement in _SCHEMA:
                conn.execute(statement)

    # Guesses

    def foresee(self, card: Card, guess: Callable[[], Awaitable[str | None]]) -> None:
        """Guess your answer to *card* while it waits for you. Never delays the card, never raises.

        *guess* gives a decision, or None when north does not know.
        """
        if card.spends_money or self._memory.latest(card.agent, card.action_key) is not None:
            return
        self._start(self._foresee(card.id, guess))

    async def _foresee(self, card_id: str, guess: Callable[[], Awaitable[str | None]]) -> None:
        model = self._model()
        try:
            guessed = await guess()
            await asyncio.to_thread(self._keep_guess, guessed or _UNSURE, model, card_id=card_id)
        except Exception:
            logger.info("Readiness: no guess for card %s", card_id, exc_info=True)

    def _keep_guess(self, guess: str, model: str, *, card_id: str = "", decision_id: int = 0) -> None:
        with open_db_connection(self._db_path) as conn:
            conn.execute(
                "INSERT INTO readiness_guesses (card_id, decision_id, guess, model, made_at) VALUES (?, ?, ?, ?, ?)",
                (card_id, decision_id, guess, model, _now()),
            )

    # The score

    def _decisions(self) -> list[dict[str, Any]]:
        """Your approve or reject of each action, the first time only, newest first, with north's guess at it."""
        with open_db_connection(self._db_path) as conn:
            guesses = conn.execute(
                "SELECT * FROM readiness_guesses WHERE model = ? ORDER BY id", (self._model(),)
            ).fetchall()
        of_card: dict[str, tuple[str, str]] = {}
        of_decision: dict[int, str] = {}
        for guess in guesses:
            if guess["decision_id"]:
                of_decision[guess["decision_id"]] = guess["guess"]
            else:
                of_card.setdefault(guess["card_id"], (guess["made_at"], guess["guess"]))
        rows = self._memory.first_decisions()
        for row in rows:
            made_at, guessed = of_card.get(row["card_id"], ("", ""))
            # Saved after your answer, it may have been made knowing it.
            in_time = bool(guessed) and made_at < row["decided_at"]
            row["guess"] = guessed if in_time else of_decision.get(row["id"], "")
            row["area"] = area_of(row)
        return rows

    def status(self) -> dict[str, Any]:
        """What the page shows: each area with its score, the last check, and that check's practice questions."""
        by_area: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in self._decisions():
            by_area[row["area"]].append(row)
        with open_db_connection(self._db_path) as conn:
            last = conn.execute("SELECT * FROM readiness_checks ORDER BY id DESC LIMIT 1").fetchone()
            questions = (
                conn.execute("SELECT * FROM readiness_questions WHERE check_id = ? ORDER BY id", (last["id"],))
                if last
                else ()
            )
            shown = [_shown_question(question) for question in questions]
        areas = [_score(area, rows) for area, rows in by_area.items()]
        areas.sort(key=lambda area: (area["area"] == PAYMENTS, -area["handled"], area["area"]))
        return {
            "areas": areas,
            "checked_at": last["at"] if last else "",
            "model_changed": bool(last) and last["model"] != self._model(),
            "questions": shown,
            "checking": self._progress.running,
            "done": self._progress.done,
            "total": self._progress.total,
            "error": self._progress.error,
        }

    # Check now

    def check(self) -> None:
        """Start a check, unless one is running: guess at past decisions, then write the practice questions."""
        if self._progress.running:
            return
        self._progress = _Progress(running=True)
        self._start(self._check())

    async def _check(self) -> None:
        progress = self._progress
        try:
            model = self._model()
            rows = await asyncio.to_thread(self._decisions)
            await self._replay([row for row in rows if not row["guess"] and row["area"] != PAYMENTS], model)
            questions = await self._write_questions(await asyncio.to_thread(self._decisions))
            await asyncio.to_thread(self._keep_check, model, questions)
        except Exception as exc:
            logger.warning("Readiness: the check did not finish", exc_info=True)
            # The guesses run together, so what failed is inside a group.
            cause = exc.exceptions[0] if isinstance(exc, ExceptionGroup) else exc
            progress.error = "No model could answer." if missing_resource(cause) else "The check did not finish."
        finally:
            progress.running = False

    async def _replay(self, rows: list[dict[str, Any]], model: str) -> None:
        """Guess at your latest decisions that have no guess, several in one call, each from older ones alone."""
        rows = sorted(rows[:_REPLAY_LIMIT], key=lambda row: row["id"])
        self._progress.total = len(rows)
        slots = asyncio.Semaphore(_AT_ONCE)

        async def guess(batch: list[dict[str, Any]]) -> None:
            async with slots:
                asked = [(row["agent"], row["text"]) for row in batch]
                guesses = await self._decider.guess_many(asked, before=batch[0]["id"])
            if not guesses:
                raise ValueError("the model's reply held no guess")
            # One it left out gets no guess now, and the next check asks about it again.
            for place, guess in guesses.items():
                await asyncio.to_thread(
                    self._keep_guess, guess.decision or _UNSURE, model, decision_id=batch[place]["id"]
                )
            self._progress.done += len(batch)

        async with asyncio.TaskGroup() as group:
            for start in range(0, len(rows), _BATCH):
                group.create_task(guess(rows[start : start + _BATCH]))

    async def _write_questions(self, rows: list[dict[str, Any]]) -> list[dict[str, str]]:
        """Practice questions on the areas north knows least, each with north's guess, made before you see it."""
        by_area: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            if row["area"] != PAYMENTS:
                by_area[row["area"]].append(row)
        weakest = sorted(by_area, key=lambda area: _weakness(_score(area, by_area[area])))[:_QUESTIONS]
        if not weakest:
            return []
        response = await self._inference_router.complete(
            CompletionRequest(
                prompt=load_prompt("prompts/readiness_questions.md").format(
                    count=_QUESTIONS, areas="\n\n".join(_examples(area, by_area[area]) for area in weakest)
                ),
                component=COMPONENT,
                json_mode=True,
            )
        )
        reply = extract_json(response.text)
        found = reply.get("questions") if isinstance(reply, dict) else None
        questions = []
        for item in found if isinstance(found, list) else []:
            area = str(item.get("area") or "") if isinstance(item, dict) else ""
            text = str(item.get("question") or "").strip() if area in weakest else ""
            if not text or len(questions) == _QUESTIONS:
                continue
            agent = Counter(row["agent"] for row in by_area[area]).most_common(1)[0][0]
            questions.append({"area": area, "agent": agent, "question": text})
        if not questions:
            return []
        guesses = await self._decider.guess_many([(q["agent"], q["question"]) for q in questions])
        return [
            questions[place] | {"guess": guess.decision or _UNSURE, "why": guess.reason}
            for place, guess in sorted(guesses.items())
        ]

    def _keep_check(self, model: str, questions: list[dict[str, str]]) -> None:
        with open_db_connection(self._db_path) as conn:
            check_id = conn.execute("INSERT INTO readiness_checks (at, model) VALUES (?, ?)", (_now(), model)).lastrowid
            conn.executemany(
                "INSERT INTO readiness_questions (check_id, area, agent, question, guess, why) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [(check_id, q["area"], q["agent"], redact(q["question"]), q["guess"], q["why"]) for q in questions],
            )

    def answer(self, question_id: int, yes: bool, reason: str = "") -> dict[str, Any] | None:
        """Keep your answer to a practice question, and return it with north's guess. None: nothing to answer."""
        with open_db_connection(self._db_path) as conn:
            # The guard is the update itself: two presses must not keep two answers.
            changed = conn.execute(
                "UPDATE readiness_questions SET answer = ? WHERE id = ? AND answer = ''",
                (ApprovalDecision.APPROVED if yes else ApprovalDecision.REJECTED, question_id),
            ).rowcount
            question = conn.execute("SELECT * FROM readiness_questions WHERE id = ?", (question_id,)).fetchone()
        if not changed:
            return None
        said = "Yes" if yes else "No"
        reason = reason.strip()
        card = Card.new(
            type=CardType.QUESTION,
            agent=question["agent"],
            title="Practice question",
            message=question["question"],
            source=PRACTICE_SOURCE,
        ).model_copy(update={"id": _practice_card(question_id)})
        self._memory.record(
            question["agent"],
            "",
            ApprovalDecision.ANSWERED,
            card=card,
            chosen_option=f"{said}: {reason}" if reason else said,
        )
        return _shown_question(question)

    def take_back(self, question_id: int) -> bool:
        """Remove your answer to a practice question, from here and from what north reads about you."""
        with open_db_connection(self._db_path) as conn:
            changed = conn.execute(
                "UPDATE readiness_questions SET answer = '' WHERE id = ? AND answer != ''", (question_id,)
            ).rowcount
        if changed:
            self._memory.drop_practice(_practice_card(question_id))
        return bool(changed)

    def _start(self, work: Any) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


def _score(area: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """One area's row in the meter. *rows* are its decisions, newest first."""
    guessed = [row for row in rows if row["guess"]][:_RECENT]
    yeses = [row for row in guessed if row["decision"] == ApprovalDecision.APPROVED]
    noes = [row for row in guessed if row["decision"] == ApprovalDecision.REJECTED]
    known = sum(row["guess"] == ApprovalDecision.APPROVED for row in yeses)
    # Unsure is not a miss: north would not have said yes.
    caught = sum(row["guess"] != ApprovalDecision.APPROVED for row in noes)
    score = {
        "area": area,
        "handled": len(rows),
        "compared": len(guessed),
        "noes": len(noes),
        "noes_caught": caught,
        "yeses": len(yeses),
        "yeses_known": known,
    }
    if area == PAYMENTS:
        return score | {"standing": Standing.RULES_ONLY, "needs": ""}
    if not guessed:
        return score | {"standing": Standing.TOO_FEW, "needs": ""}
    missing = {
        ("decision to test on", "decisions to test on"): READY_DECISIONS - len(guessed),
        ("no", "noes"): READY_OF_EACH - len(noes),
        ("yes", "yeses"): READY_OF_EACH - len(yeses),
    }
    if short := [f"{count} more {one if count == 1 else many}" for (one, many), count in missing.items() if count > 0]:
        return score | {"standing": Standing.TOO_FEW, "needs": ", ".join(short)}
    ready = len(noes) - caught <= READY_MISSED_NOES and known >= READY_KNOWN_YESES * len(yeses)
    return score | {"standing": Standing.READY if ready else Standing.LEARNING, "needs": ""}


def _weakness(score: dict[str, Any]) -> tuple[bool, int, int]:
    """Sorts the area to ask about first: not ready, then the most noes missed, then the most work."""
    return (
        score["standing"] == Standing.READY,
        score["noes_caught"] - score["noes"],
        -score["handled"],
    )


def _examples(area: str, rows: list[dict[str, Any]]) -> str:
    lines = [f"- {row['decision']}: {' '.join(str(row['text']).split())[:_EXAMPLE_CHARS]}" for row in rows[:_EXAMPLES]]
    return "\n".join([f"Area: {area}", *lines])


def _shown_question(question: Any) -> dict[str, Any]:
    """A practice question for the page. North's guess is left out until you answer: seeing it would sway you."""
    shown = {key: question[key] for key in ("id", "area", "question", "answer")}
    return shown | ({"guess": question["guess"], "why": question["why"]} if question["answer"] else {})


def _practice_card(question_id: int) -> str:
    return f"practice-{question_id}"


def _now() -> str:
    return datetime.now(UTC).isoformat()
