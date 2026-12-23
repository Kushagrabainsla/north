"""What your yes or no covers: the rules your answers make, checked in code.

An old yes used to decide every later action of its kind in Autonomous mode, whoever it
was for: a yes to a payment of 20 let one of 5000 through, and a no to one person refused
everybody (issue #174). Now an answer covers only the action it was given to, until you say
it covers more. After you answer a card, north asks once for each kind of action:

- after a yes, what it should cover: only that one, or more like it up to a limit;
- after a no, what was wrong: only that one, and why, or never any like it.

The answer is a row here. A rule names the kind of action (`Action.kind_of`) and, for a yes,
the flow it was given in; it can hold a number for each day and, for a payment, an amount.
`ApprovalPolicy` asks `ruling` before anything learned. The model never sees a rule as
something to weigh, and cannot raise a limit.

Two things are never offered. A payment whose amount north could not read gets no rule: a
rule that cannot check the amount is the old bug again. And a plain action that a standing
rule can already name (`approval.standing_rules`) keeps that one question.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from approval.models import ApprovalDecision, Card, CardType
from utils.db import open_db_connection
from utils.money import Money
from utils.time import local_timezone

if TYPE_CHECKING:
    from approval.policy import Action

logger = logging.getLogger(__name__)

# The `Card.source` of the two questions.
AFTER_YES = "coverage_after_yes"
AFTER_NO = "coverage_after_no"
SOURCES = frozenset({AFTER_YES, AFTER_NO})

ONLY_THIS = "Only this one"
ALL_LIKE_IT = "All like this"
NEVER = "Never do any like this"
_DEFAULT_LIMIT = 10
_PAYMENT_LIMITS = (1, 5)
_LIMIT = re.compile(r"(?:^|\s)(\d{1,4})\s*(?:/|a|per|each|every)\s*day\b", re.IGNORECASE)
_WRONG_PREFIX = f"{ONLY_THIS}: "
_CARD_TEXT_CHARS = 300
# A "never" holds in every flow and outside them; a yes holds where it was given.
_EVERYWHERE = "*"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS coverage_rules (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    agent       TEXT NOT NULL,
    kind        TEXT NOT NULL,
    flow        TEXT NOT NULL DEFAULT '',
    after       TEXT NOT NULL,
    covers      TEXT NOT NULL,
    daily_limit INTEGER,
    max_amount  TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    UNIQUE (agent, kind, flow, after)
)
"""
_USE_SCHEMA = """
CREATE TABLE IF NOT EXISTS coverage_use (
    rule_id INTEGER NOT NULL,
    day     TEXT    NOT NULL,
    count   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (rule_id, day)
)
"""


class Covers(StrEnum):
    ONCE = "once"  # only the action you answered: north asks about the next one, and not about coverage again
    MORE = "more"
    NEVER = "never"


@dataclass(frozen=True)
class Terms:
    """What one answer of yours says it covers."""

    covers: Covers
    daily_limit: int | None = None
    max_amount: str = ""
    reason: str = ""


@dataclass(frozen=True)
class RuleRuling:
    allowed: bool
    why: str


class CoverageRules:
    """The rules your answers made, and how often each was used today."""

    def __init__(self, db_path: Path, flow_of: Callable[[str], str] | None = None) -> None:
        self._db_path = db_path
        self._flow_of = flow_of
        with open_db_connection(db_path) as conn:
            conn.execute(_SCHEMA)
            conn.execute(_USE_SCHEMA)

    def flow(self, task_id: str | None) -> str:
        """The flow *task_id* is a step of, or "" outside one.

        Raises what the lookup raises: a rule for work outside flows must not be used
        because north could not tell.
        """
        return self._flow_of(task_id) if self._flow_of is not None and task_id else ""

    def ruling(self, action: Action, task_id: str | None) -> RuleRuling | None:
        """What your rules say about *action*, or None when none covers it. An allowed one counts as used.

        Any fault is "no rule covers it", which asks more, never less - except a "never" that
        could not be read, which the tiers after this one still judge.
        """
        if not action.kind_of:
            return None
        try:
            if self._never(action.agent, action.kind_of):
                return RuleRuling(False, f"your rule: never {action.kind_of}")
            return self._yes_ruling(action, self.flow(task_id))
        except Exception:
            logger.warning("Coverage: could not read your rules for %r", action.kind_of, exc_info=True)
            return None

    def forbids(self, action: Action) -> RuleRuling | None:
        """Your "never" for *action*, or None. The one rule Safe mode applies: it asks about the rest."""
        try:
            never = bool(action.kind_of) and self._never(action.agent, action.kind_of)
        except Exception:
            logger.warning("Coverage: could not read your rules for %r", action.kind_of, exc_info=True)
            return None
        return RuleRuling(False, f"your rule: never {action.kind_of}") if never else None

    def _yes_ruling(self, action: Action, flow: str) -> RuleRuling | None:
        rule = self._row(action.agent, action.kind_of, flow, AFTER_YES)
        if rule is None or rule["covers"] != Covers.MORE:
            return None
        if action.spends_money:
            limit, amount = Money.stored(rule["max_amount"]), Money.stored(action.amount)
            if limit is None or amount is None or limit.currency != amount.currency:
                return None  # nothing to compare: this payment is not what you ruled on
            if not limit.covers(amount):
                return RuleRuling(False, f"{amount} is over your limit of {limit} for {action.kind_of}")
        if not self._use(int(rule["id"]), rule["daily_limit"]):
            return RuleRuling(False, f"your limit of {rule['daily_limit']} a day is reached for {action.kind_of}")
        return RuleRuling(True, f"your rule: {_words(rule)}")

    def _use(self, rule_id: int, limit: int | None) -> bool:
        """Count one use today; False, and nothing counted, when the limit is reached.

        One statement, so two tasks at once cannot both take the last one.
        """
        today = datetime.now(local_timezone()).date().isoformat()
        with open_db_connection(self._db_path) as conn:
            conn.execute("INSERT OR IGNORE INTO coverage_use (rule_id, day, count) VALUES (?, ?, 0)", (rule_id, today))
            return bool(
                conn.execute(
                    "UPDATE coverage_use SET count = count + 1 "
                    "WHERE rule_id = ? AND day = ? AND (? IS NULL OR count < ?)",
                    (rule_id, today, limit, limit),
                ).rowcount
            )

    def _row(self, agent: str, kind: str, flow: str, after: str) -> Any:
        with open_db_connection(self._db_path) as conn:
            return conn.execute(
                "SELECT * FROM coverage_rules WHERE agent = ? AND kind = ? AND flow = ? AND after = ?",
                (agent, kind, flow, after),
            ).fetchone()

    def _never(self, agent: str, kind: str) -> bool:
        return self._row(agent, kind, _EVERYWHERE, AFTER_NO) is not None

    def settled(self, agent: str, kind: str, flow: str, after: str) -> bool:
        """Whether you already said what a yes (or a no) to this kind covers."""
        return self._never(agent, kind) or self._row(agent, kind, flow, after) is not None

    def keep(self, agent: str, kind: str, flow: str, after: str, terms: Terms) -> None:
        """Keep what you said. A "never" replaces every yes to that kind."""
        with open_db_connection(self._db_path) as conn:
            if terms.covers is Covers.NEVER:
                flow = _EVERYWHERE
                conn.execute("DELETE FROM coverage_rules WHERE agent = ? AND kind = ?", (agent, kind))
            conn.execute(
                "INSERT OR REPLACE INTO coverage_rules (agent, kind, flow, after, covers, daily_limit, max_amount, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (agent, kind, flow, after, terms.covers, terms.daily_limit, terms.max_amount, _now()),
            )

    def all(self) -> list[dict[str, Any]]:
        """Every rule, newest first, in words, with how often it was used today: what the Memory page shows."""
        today = datetime.now(local_timezone()).date().isoformat()
        with open_db_connection(self._db_path) as conn:
            rows = conn.execute(
                "SELECT r.*, COALESCE(u.count, 0) AS used_today FROM coverage_rules r "
                "LEFT JOIN coverage_use u ON u.rule_id = r.id AND u.day = ? ORDER BY r.id DESC",
                (today,),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "covers": row["covers"],
                "words": _words(row),
                "flow": "" if row["flow"] == _EVERYWHERE else row["flow"],
                "daily_limit": row["daily_limit"],
                "used_today": row["used_today"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def remove(self, rule_id: int) -> bool:
        """Withdraw one rule. North asks about that kind of action again, and what your answer covers."""
        with open_db_connection(self._db_path) as conn:
            conn.execute("DELETE FROM coverage_use WHERE rule_id = ?", (rule_id,))
            return bool(conn.execute("DELETE FROM coverage_rules WHERE id = ?", (rule_id,)).rowcount)

    def forget_flow(self, flow: str) -> int:
        """Withdraw the rules given in *flow*, which is gone: a new flow of that name must not inherit them."""
        if not flow:
            return 0
        with open_db_connection(self._db_path) as conn:
            return conn.execute("DELETE FROM coverage_rules WHERE flow = ?", (flow,)).rowcount


def question(card: Card, decision: str, reason: str, rules: CoverageRules, waiting: list[Card]) -> Card | None:
    """What to ask after you answered *card*, or None when there is nothing to settle.

    Asked once for each kind of action, and only on a card of its own that nothing waits for.
    Left unanswered, your answer covers that one action.
    """
    if card.type is not CardType.APPROVAL or not card.kind_of or card.rule_scope or card.source:
        return None
    if decision == ApprovalDecision.APPROVED:
        after = AFTER_YES
    elif decision == ApprovalDecision.REJECTED:
        after = AFTER_NO
    else:
        return None
    if after == AFTER_YES and card.spends_money and not card.amount:
        return None
    flow = rules.flow(card.task_id)
    if rules.settled(card.agent, card.kind_of, flow, after):
        return None
    if any(w.source == after and (w.agent, w.kind_of) == (card.agent, card.kind_of) for w in waiting):
        return None
    ask = _after_yes if after == AFTER_YES else _after_no
    title, message, options = ask(card, flow, reason)
    return Card.new(
        type=CardType.QUESTION,
        task_id=card.task_id,
        agent=card.agent,
        title=title,
        message=message,
        options=options,
        blocking=False,
        source=after,
        kind_of=card.kind_of,
        spends_money=card.spends_money,
        amount=card.amount,
        about=card.id,
    )


def _after_yes(card: Card, flow: str, _reason: str) -> tuple[str, str, list[str]]:
    where = f'in the flow "{flow}"' if flow else "outside flows"
    if card.spends_money:
        options = [ONLY_THIS, *(f"Up to {card.amount} each time, {n} a day" for n in _PAYMENT_LIMITS)]
        own = "You can also type another number a day."
    else:
        options = [ONLY_THIS, f"Up to {_DEFAULT_LIMIT} a day", ALL_LIKE_IT]
        own = 'You can also type a number, such as "25 a day".'
    return (
        "What should this cover?",
        f"You approved this:\n{_shown(card)}\n\n"
        f"In Autonomous mode, may north do more like it {where} without asking?\n"
        f"Like it means: {card.kind_of}.\n{own} You can remove the rule on the Memory page.",
        options,
    )


def _after_no(card: Card, _flow: str, reason: str) -> tuple[str, str, list[str]]:
    # Said already, "what was wrong" is not asked again.
    only = [ONLY_THIS] if reason else [f"{_WRONG_PREFIX}{why}" for why in _reasons(card)]
    return (
        "What does your no cover?",
        f"You rejected this:\n{_shown(card)}\n\n"
        f"Like it means: {card.kind_of}.\nYou can also say in your own words what was wrong.",
        [*only, NEVER],
    )


def _reasons(card: Card) -> tuple[str, ...]:
    if card.spends_money:
        return ("wrong item", "too expensive", "bad timing")
    if card.reaches_third_party:
        return ("wrong person or place", "wrong message", "bad timing")
    return ("not ready", "wrong target", "bad timing")


def answer(card: Card, reply: str) -> Terms | None:
    """What your *reply* to one of the two questions says, or None when it says nothing.

    A reply that is no option and names no number covers only the one action. After a no it is the reason.
    """
    reply = reply.strip()
    if card.source not in SOURCES or not reply:
        return None
    if card.source == AFTER_NO:
        if reply == NEVER:
            return Terms(Covers.NEVER)
        return Terms(Covers.ONCE, reason="" if reply == ONLY_THIS else reply.removeprefix(_WRONG_PREFIX))
    amount = card.amount if card.spends_money else ""
    if found := _LIMIT.search(reply):
        limit = int(found[1])
        return Terms(Covers.MORE, daily_limit=limit, max_amount=amount) if limit else Terms(Covers.ONCE)
    if reply == ALL_LIKE_IT and not card.spends_money:
        return Terms(Covers.MORE)
    return Terms(Covers.ONCE)


def _shown(card: Card) -> str:
    return card.message.strip()[:_CARD_TEXT_CHARS]


def _words(rule: Any) -> str:
    """A rule as you read it: 'up to 10 a day, in the flow "outreach": browser Click "Send" on x.com'."""
    if rule["covers"] == Covers.NEVER:
        return f"never {rule['kind']}"
    if rule["covers"] == Covers.ONCE:
        return f"only the one you answered: {rule['kind']}"
    each = f"up to {rule['max_amount']} each time, " if rule["max_amount"] else ""
    often = f"up to {rule['daily_limit']} a day" if rule["daily_limit"] is not None else "any number"
    where = f'in the flow "{rule["flow"]}"' if rule["flow"] else "outside flows"
    return f"{each}{often}, {where}: {rule['kind']}"


def _now() -> str:
    return datetime.now(UTC).isoformat()
