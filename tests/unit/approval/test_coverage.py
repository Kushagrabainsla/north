"""Your yes or no covers what you say it covers, and nothing more (issue #174).

In Autonomous mode one yes to a kind of action decided every later one of it: a payment of 5
let one of 5000 through, and a no to one person refused everybody.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from approval import coverage
from approval.approval_memory import ApprovalMemory
from approval.approvals import Approvals, Request
from approval.coverage import AFTER_NO, AFTER_YES, NEVER, ONLY_THIS, CoverageRules, Covers, Terms
from approval.interaction import UserInteraction
from approval.models import ApprovalDecision, Card, CardType, DecidedBy
from approval.policy import Action, ActionKind, Answer, ApprovalPolicy, Verdict
from approval.store import ApprovalStore
from config.approval_mode import ApprovalMode
from orchestrator.orchestrator import Orchestrator
from tools.universal import browser_describe

_INVITE = 'browser Click "Send invitation" on www.linkedin.com in profile Work'
_FLOW_TASKS = {"run-1": "outreach", "run-2": "outreach", "other-run": "newsletter"}


def _click(text: str, url: str) -> Action:
    page, button = browser_describe._Page(url=url), browser_describe._Element(text=text, role="button")
    return browser_describe._request("click", {"uid": "1"}, page, button).action


def _invite(person: str) -> Action:
    return Action(
        agent="browser",
        kind=ActionKind.BROWSER,
        summary=f"invite {person}",
        args=person,
        reaches_third_party=True,
        kind_of=_INVITE,
    )


def _merge(number: int) -> Action:
    return Action(
        agent="gh",
        kind=ActionKind.GITHUB,
        summary=f"gh pr merge {number}",
        args=str(number),
        leaves_sandbox=True,
        kind_of="gh pr_merge in /repo",
    )


class _North:
    """The real store, memory, policy and orchestrator, with a person who answers cards."""

    def __init__(self, tmp_path: Path) -> None:
        self.mode = ApprovalMode.ASK
        self.decider = MagicMock(rule=AsyncMock(return_value=None))
        self.memory = ApprovalMemory(tmp_path / "memory.db", flow_of=lambda task: _FLOW_TASKS.get(task, ""))
        self.store = ApprovalStore()
        self.policy = ApprovalPolicy(mode_provider=lambda: self.mode, approval_memory=self.memory, decider=self.decider)
        self.ledger = MagicMock(write=AsyncMock())
        stream = MagicMock(emit=AsyncMock())
        interaction = UserInteraction(self.store, stream_manager=stream)
        self.orchestrator = Orchestrator(
            ledger=self.ledger,
            agent=MagicMock(),
            north_star_checker=MagicMock(),
            failure_handler=MagicMock(),
            interaction=interaction,
            stream_manager=stream,
            approval_store=self.store,
            approval_memory=self.memory,
        )

    async def answers(self, action: Action, decision: str, *, task: str = "chat", reason: str = "") -> Card | None:
        """You answer the card for *action*; returns what north asks next, if anything."""
        before = {card.id for card in self.store.pending()}
        card = Approvals._card(Request(action, "Card", action.summary), task)
        self.store.add(card)
        await self.orchestrator.respond_approval(card.id, decision, "", reason=reason)
        return next((c for c in self.store.pending() if c.id not in before), None)

    async def says(self, question: Card | None, reply: str) -> None:
        assert question is not None
        await self.orchestrator.respond_approval(question.id, ApprovalDecision.ANSWERED, reply)

    async def verdict(self, action: Action, task: str = "chat") -> Verdict:
        self.mode = ApprovalMode.AUTONOMOUS
        return (await self.policy.rule(action, task)).verdict


@pytest.fixture
def north(tmp_path: Path) -> _North:
    return _North(tmp_path)


# ── An answer covers only the action it was given to ─────────────────────────


@pytest.mark.parametrize(
    ("first", "next_one"),
    [
        (_click("Pay now", "https://shop.test/checkout?o=1"), _click("Pay now", "https://shop.test/checkout?o=2")),
        (_invite("Ann"), _invite("Bob")),
        (_merge(1), _merge(2)),
    ],
    ids=["payment", "send", "merge"],
)
async def test_one_yes_does_not_decide_the_next(north: _North, first: Action, next_one: Action) -> None:
    await north.answers(first, "approved")
    assert await north.verdict(next_one) is Verdict.ASK


async def test_a_no_to_ann_does_not_refuse_bob(north: _North) -> None:
    await north.says(await north.answers(_invite("Ann"), "rejected"), f"{ONLY_THIS}: wrong person or place")
    assert await north.verdict(_invite("Bob")) is Verdict.ASK


async def test_what_you_forget_decides_nothing(north: _North) -> None:
    await north.answers(_merge(1), "approved")
    [learned] = north.memory.all_decisions()
    assert north.memory.forget(learned["fingerprint"])
    assert await north.verdict(_merge(1)) is Verdict.ASK
    assert await north.verdict(_merge(2)) is Verdict.ASK


# ── The questions ────────────────────────────────────────────────────────────


async def test_after_a_yes_north_asks_once_what_it_covers(north: _North) -> None:
    question = await north.answers(_invite("Ann"), "approved")

    assert question is not None and question.source == AFTER_YES and not question.blocking
    assert question.options == [ONLY_THIS, "Up to 10 a day", "All like this"]
    assert _INVITE in question.message

    assert await north.answers(_invite("Bob"), "approved") is None, "it already waits for your answer"
    await north.says(question, ONLY_THIS)
    assert await north.answers(_invite("Carl"), "approved") is None, "you answered it"
    assert await north.verdict(_invite("Dan")) is Verdict.ASK


async def test_after_a_no_north_asks_what_was_wrong_and_the_decider_reads_it(north: _North) -> None:
    question = await north.answers(_invite("Ann"), "rejected")
    assert question is not None and question.options[-1] == NEVER
    assert all(option.startswith(ONLY_THIS) for option in question.options[:-1])

    await north.says(question, "never write to clients on a Sunday")

    [row] = await north.memory.matching("invite", "browser", approvals=5, answers=5)
    assert row["reason"] == "never write to clients on a Sunday"


async def test_a_reason_you_already_gave_is_not_asked_for_again(north: _North) -> None:
    question = await north.answers(_invite("Ann"), "rejected", reason="she left")
    assert question is not None and question.options == [ONLY_THIS, NEVER]


async def test_a_harmless_action_brings_no_question(north: _North) -> None:
    click = _click("Next", "https://shop.test/items")
    assert click.kind_of and await north.answers(click, "approved") is None


async def test_a_payment_with_no_readable_amount_gets_no_rule(north: _North) -> None:
    assert await north.answers(_click("Pay now", "https://shop.test/checkout"), "approved") is None


async def test_your_answer_about_a_rule_is_kept_only_as_the_rule(north: _North) -> None:
    """Kept as an answer or a fact too, it went on speaking for you after you removed the rule."""
    await north.says(await north.answers(_merge(1), "approved"), "All like this")

    assert north.memory.answers(5) == []
    assert "clarification_answered" not in [call.args[0].action for call in north.ledger.write.await_args_list]
    [rule] = north.memory.rules.all()
    assert north.memory.rules.remove(rule["id"])
    assert await north.verdict(_merge(2)) is Verdict.ASK


# ── The rules, checked in code ───────────────────────────────────────────────


async def test_the_daily_outreach_runs_under_one_rule_up_to_its_limit(north: _North) -> None:
    """Issue #134: it asked about each new person of a kind you had approved."""
    await north.says(await north.answers(_invite("Ann"), "approved", task="run-1"), "3 a day")

    verdicts = [await north.verdict(_invite(f"person {n}"), "run-2") for n in range(4)]

    assert verdicts == [Verdict.ALLOW] * 3 + [Verdict.REFUSE]
    north.decider.rule.assert_not_awaited()
    ruling = await north.policy.rule(_invite("one more"), "run-2")
    assert "limit of 3 a day" in ruling.rule and ruling.decided_by == DecidedBy.REPLAY


async def test_the_limit_starts_again_the_next_day(north: _North, monkeypatch: pytest.MonkeyPatch) -> None:
    await north.says(await north.answers(_merge(1), "approved"), "1 a day")
    assert [await north.verdict(_merge(n)) for n in (2, 3)] == [Verdict.ALLOW, Verdict.REFUSE]

    class _Tomorrow(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206
            return datetime.now(tz) + timedelta(days=1)

    monkeypatch.setattr(coverage, "datetime", _Tomorrow)
    assert await north.verdict(_merge(4)) is Verdict.ALLOW


async def test_a_yes_holds_only_in_the_flow_it_was_given_in(north: _North) -> None:
    await north.says(await north.answers(_invite("Ann"), "approved", task="run-1"), "All like this")

    assert await north.verdict(_invite("Bob"), "run-2") is Verdict.ALLOW
    assert await north.verdict(_invite("Bob"), "other-run") is Verdict.ASK
    assert await north.verdict(_invite("Bob"), "chat") is Verdict.ASK


async def test_a_deleted_flow_takes_its_rules_with_it(north: _North) -> None:
    await north.says(await north.answers(_invite("Ann"), "approved", task="run-1"), "All like this")
    assert north.memory.rules.forget_flow("outreach") == 1
    assert await north.verdict(_invite("Bob"), "run-2") is Verdict.ASK


async def test_a_payment_rule_stops_at_the_amount_and_needs_one_to_compare(north: _North) -> None:
    pay = lambda words: _click(words, "https://shop.test/checkout")  # noqa: E731
    question = await north.answers(pay("Pay $20.00"), "approved")
    assert question is not None and question.options == [
        ONLY_THIS,
        "Up to $ 20.00 each time, 1 a day",
        "Up to $ 20.00 each time, 5 a day",
    ]
    await north.says(question, question.options[2])

    assert await north.verdict(pay("Pay $19.50")) is Verdict.ALLOW
    assert await north.verdict(pay("Pay $5,000")) is Verdict.REFUSE
    assert await north.verdict(pay("Pay €5.00")) is Verdict.ASK, "another currency cannot be compared"
    assert await north.verdict(pay("Pay now")) is Verdict.ASK, "no amount to compare"


async def test_all_like_this_is_not_a_way_round_the_amount(north: _North) -> None:
    question = await north.answers(_click("Pay $20.00", "https://shop.test/checkout"), "approved")
    await north.says(question, "All like this")
    assert await north.verdict(_click("Pay $1.00", "https://shop.test/checkout")) is Verdict.ASK


async def test_never_holds_everywhere_and_in_safe_mode_and_ends_an_earlier_yes(north: _North) -> None:
    await north.says(await north.answers(_invite("Ann"), "approved", task="run-1"), "All like this")
    await north.says(await north.answers(_invite("Bob"), "rejected"), NEVER)

    for task in ("run-2", "other-run", "chat"):
        assert await north.verdict(_invite("Carl"), task) is Verdict.REFUSE
    north.mode = ApprovalMode.SAFE
    assert (await north.policy.rule(_invite("Carl"), "chat")).verdict is Verdict.REFUSE
    assert await north.answers(_invite("Dan"), "approved") is None


async def test_ask_and_safe_still_ask_about_what_a_yes_covers(north: _North) -> None:
    await north.says(await north.answers(_invite("Ann"), "approved"), "All like this")
    for mode in (ApprovalMode.ASK, ApprovalMode.SAFE):
        north.mode = mode
        assert (await north.policy.rule(_invite("Bob"), "chat")).verdict is Verdict.ASK


async def test_a_rule_never_covers_a_change_to_north_itself(north: _North) -> None:
    change = Action(
        agent="gh", kind=ActionKind.GITHUB, summary="x", leaves_sandbox=True, changes_north=True, kind_of="k"
    )
    north.memory.rules.keep("gh", "k", "", AFTER_YES, Terms(Covers.MORE))
    assert await north.verdict(change) is Verdict.ASK


async def test_when_the_flow_cannot_be_told_no_yes_applies(tmp_path: Path) -> None:
    def broken(task: str) -> str:
        raise OSError("locked")

    CoverageRules(tmp_path / "m.db").keep("browser", _INVITE, "", AFTER_YES, Terms(Covers.MORE))
    assert CoverageRules(tmp_path / "m.db", broken).ruling(_invite("Bob"), "run-1") is None


async def test_the_page_lists_each_rule_in_words_with_its_use(north: _North) -> None:
    await north.says(await north.answers(_invite("Ann"), "approved", task="run-1"), "Up to 10 a day")
    await north.verdict(_invite("Bob"), "run-1")

    [rule] = north.memory.rules.all()

    assert rule["words"] == f'up to 10 a day, in the flow "outreach": {_INVITE}'
    assert (rule["used_today"], rule["daily_limit"], rule["covers"]) == (1, 10, "more")


@pytest.mark.parametrize(
    ("source", "reply", "terms"),
    [
        (AFTER_YES, "25 a day", Terms(Covers.MORE, daily_limit=25)),
        (AFTER_YES, "0 a day", Terms(Covers.ONCE)),
        (AFTER_YES, "sure", Terms(Covers.ONCE)),
        (AFTER_NO, ONLY_THIS, Terms(Covers.ONCE)),
        (AFTER_NO, f"{ONLY_THIS}: wrong message", Terms(Covers.ONCE, reason="wrong message")),
        ("standing_rule", "25 a day", None),
    ],
)
def test_a_reply_that_is_no_clear_rule_covers_only_the_one(source: str, reply: str, terms: Terms | None) -> None:
    card = Card.new(type=CardType.QUESTION, agent="gh", title="t", message="m", source=source)
    assert coverage.answer(card, reply) == terms


async def test_the_decider_still_decides_what_no_rule_covers(north: _North) -> None:
    north.decider.rule.return_value = Answer("approved", "", "you asked for it", DecidedBy.MEMORY_DECIDER)
    await north.answers(_merge(1), "approved")
    assert await north.verdict(_merge(2)) is Verdict.ALLOW
    north.decider.rule.assert_awaited_once()
