"""Forgetting a decision withdraws all it decides: the action, and every other of its kind."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from approval.approval_memory import ApprovalMemory
from approval.models import Card, CardType, action_fingerprint
from approval.policy import Action, ActionKind, ApprovalPolicy, Verdict
from config.approval_mode import ApprovalMode

_KIND = 'browser Click "Send" on mail.example'


@pytest.fixture
def db(tmp_path: Path) -> Path:
    return tmp_path / "approval_memory.db"


def _send(to: str, kind: str = _KIND) -> Action:
    return Action(agent="browser", kind=ActionKind.BROWSER, summary=f"send to {to}", args=to, kind_of=kind)


def _answer(memory: ApprovalMemory, action: Action, decision: str, title: str = "Send") -> str:
    card = Card.new(type=CardType.APPROVAL, agent="browser", title=title, message="m", kind_of=action.kind_of)
    memory.record(action.agent, action.describe(), decision, card=card)
    return action_fingerprint(action.agent, action.describe())


async def _verdict(memory: ApprovalMemory, action: Action) -> Verdict:
    # No decider: what no rule settles is a card for the user.
    policy = ApprovalPolicy(mode_provider=lambda: ApprovalMode.AUTONOMOUS, approval_memory=memory)
    return (await policy.rule(action)).verdict


async def test_a_forgotten_yes_decides_nothing(db: Path) -> None:
    memory = ApprovalMemory(db)
    ann = _answer(memory, _send("ann"), "approved")
    assert await _verdict(memory, _send("bob")) is Verdict.ALLOW

    assert memory.forget(ann)

    assert await _verdict(memory, _send("bob")) is Verdict.ASK
    assert await _verdict(memory, _send("ann")) is Verdict.ASK


async def test_no_older_answer_of_the_kind_takes_over(db: Path) -> None:
    """Forgetting a no must not bring back an older yes to someone else."""
    memory = ApprovalMemory(db)
    _answer(memory, _send("ann"), "approved")
    bob = _answer(memory, _send("bob"), "rejected")

    memory.forget(bob)

    assert await _verdict(memory, _send("carl")) is Verdict.ASK
    assert await _verdict(memory, _send("bob")) is Verdict.ASK
    assert await _verdict(memory, _send("ann")) is Verdict.ALLOW, "your exact yes to ann was not forgotten"


async def test_another_kind_is_left_alone(db: Path) -> None:
    memory = ApprovalMemory(db)
    other = 'browser Click "Save" on notes.example'
    ann = _answer(memory, _send("ann"), "approved")
    _answer(memory, _send("n1", other), "approved")

    memory.forget(ann)

    assert await _verdict(memory, _send("n2", other)) is Verdict.ALLOW


async def test_a_deleted_flow_takes_the_kind_of_its_cards_with_it(db: Path) -> None:
    memory = ApprovalMemory(db)
    _answer(memory, _send("ann"), "approved", title="Flow: outreach")

    assert memory.forget_cards_titled("Flow: outreach") == 1

    assert await _verdict(memory, _send("bob")) is Verdict.ASK


def test_the_page_shows_which_decision_decides_its_kind(db: Path) -> None:
    memory = ApprovalMemory(db)
    _answer(memory, _send("ann"), "approved")
    _answer(memory, _send("bob"), "rejected")

    assert [(row["decision"], row["kind"]) for row in memory.all_decisions()] == [("rejected", _KIND), ("approved", "")]


async def test_what_was_forgotten_before_this_fix_stops_deciding_once(db: Path) -> None:
    memory = ApprovalMemory(db)
    _answer(memory, _send("ann"), "approved")
    with sqlite3.connect(db) as conn:  # as the old `forget` left it, on an install that had not run this yet
        conn.execute("UPDATE decisions SET fingerprint = ''")
        conn.execute("DELETE FROM approval_memory_meta WHERE key = 'forgotten_kinds_dropped'")

    reopened = ApprovalMemory(db)

    assert await _verdict(reopened, _send("bob")) is Verdict.ASK
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT decision, kind FROM decisions").fetchall() == [("approved", "")]
