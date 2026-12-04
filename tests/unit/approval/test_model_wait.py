"""Issue #131: when no model could answer for Autonomous, the request waits for the model, not for you.

North took "no model could answer" for "the model cannot decide" and put the card to you: 36 cards
in 6 days while one account had no credit. Now the request waits in the approval layer, north asks
the model again, and one notice on the dashboard says why.
"""

from __future__ import annotations

import asyncio

import pytest

from approval.interaction import UserInteraction
from approval.model_wait import NOTICE_KEY, ModelWait
from approval.models import ApprovalDecision, Card, CardType, DecidedBy
from approval.notices import NoticeStore
from approval.policy import Action, ActionKind, Answer, ApprovalPolicy, Verdict
from approval.store import ApprovalStore
from approval.unattended import UnattendedPolicy
from config.approval_mode import ApprovalMode
from inference.exceptions import AllModelsRateLimitedError
from orchestrator.orchestrator import Orchestrator
from tests.conftest import StubDecider

NO_MODEL = AllModelsRateLimitedError("No model could serve approval_decider - credit balance is too low")
YES = Answer(ApprovalDecision.APPROVED, "", "fits the user", DecidedBy.MEMORY_DECIDER)


class NoModelAtFirst:
    """A memory decider with no model to ask: it raises until `works` is set or `failures` run out."""

    def __init__(self, answer: Answer | None = YES, *, failures: int | None = None, error: Exception = NO_MODEL):
        self._answer = answer
        self._failures = failures
        self._error = error
        self.works = False
        self.calls = 0

    async def rule(self, action, session=None):
        return self._reply()

    async def answer(self, card, session=None):
        return self._reply()

    def _reply(self) -> Answer | None:
        self.calls += 1
        if self.works or (self._failures is not None and self.calls > self._failures):
            return self._answer
        raise self._error


def _policy(decider, *, notices: NoticeStore | None = None, mode=lambda: ApprovalMode.AUTONOMOUS) -> ApprovalPolicy:
    return ApprovalPolicy(
        mode_provider=mode,
        unattended=UnattendedPolicy(),
        decider=decider,
        model_wait=ModelWait(notices, retry_seconds=0.01),
    )


def _deploy() -> Action:
    return Action(agent="bash", kind=ActionKind.SHELL_COMMAND, summary="npm run deploy", command="npm run deploy")


async def _until(condition) -> None:
    async def poll() -> None:
        while not condition():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(poll(), 5)


async def test_an_action_waits_for_the_model_and_is_not_put_to_you() -> None:
    decider = NoModelAtFirst(failures=2)

    ruling = await _policy(decider).rule(_deploy(), "t1")

    assert ruling.verdict is Verdict.ALLOW and ruling.decided_by is DecidedBy.MEMORY_DECIDER
    assert decider.calls == 3, "north asked the model again until it answered"


async def test_a_question_waits_for_the_model_too() -> None:
    answer = Answer(ApprovalDecision.ANSWERED, "Postgres", "you use it", DecidedBy.MEMORY_DECIDER)
    card = Card.new(type=CardType.QUESTION, agent="north", title="Which?", message="Which DB?", task_id="t1")

    assert await _policy(NoModelAtFirst(answer, failures=1)).answer(card) == answer


async def test_the_task_counts_as_waiting_from_the_first_failure_until_the_answer() -> None:
    decider = NoModelAtFirst()
    policy = _policy(decider)
    ruling = asyncio.create_task(policy.rule(_deploy(), "t1"))

    await _until(lambda: decider.calls >= 3)
    assert policy.model_wait.tasks() == {"t1"}

    decider.works = True
    assert (await ruling).verdict is Verdict.ALLOW
    assert policy.model_wait.tasks() == frozenset()


async def test_one_notice_says_why_and_goes_when_no_request_waits() -> None:
    notices = NoticeStore()
    decider = NoModelAtFirst()
    policy = _policy(decider, notices=notices)
    rulings = [asyncio.create_task(policy.rule(_deploy(), task)) for task in ("t1", "t2")]

    await _until(lambda: decider.calls >= 6)
    (notice,) = notices.waiting()
    assert notice.key == NOTICE_KEY and notice.title == "The approval model cannot answer"
    assert "a model is missing" in notice.message and "credit balance is too low" in notice.message
    assert "Ask or Safe" in notice.message

    decider.works = True
    await asyncio.gather(*rulings)
    assert notices.waiting() == []


async def test_a_notice_you_dismissed_does_not_come_back_each_minute() -> None:
    notices = NoticeStore()
    decider = NoModelAtFirst()
    policy = _policy(decider, notices=notices)
    ruling = asyncio.create_task(policy.rule(_deploy(), "t1"))
    await _until(lambda: notices.waiting() != [])

    notices.dismiss(notices.waiting()[0].id)
    seen = decider.calls
    await _until(lambda: decider.calls >= seen + 3)

    assert notices.waiting() == []
    ruling.cancel()


async def test_a_change_to_ask_puts_the_waiting_action_to_you() -> None:
    """The mode is read again after each wait, so you can answer the cards yourself."""
    mode = [ApprovalMode.AUTONOMOUS]
    decider = NoModelAtFirst()
    policy = _policy(decider, mode=lambda: mode[0])
    ruling = asyncio.create_task(policy.rule(_deploy(), "t1"))
    await _until(lambda: "t1" in policy.model_wait.tasks())

    mode[0] = ApprovalMode.ASK

    assert (await ruling).verdict is Verdict.ASK
    assert policy.model_wait.tasks() == frozenset()


async def test_a_model_that_cannot_decide_still_asks_you_at_once() -> None:
    """A model that answers "I cannot decide this" is a question for you. Only no answer at all waits."""
    notices = NoticeStore()
    policy = _policy(StubDecider(None), notices=notices)

    assert (await policy.rule(_deploy(), "t1")).verdict is Verdict.ASK
    assert notices.waiting() == []


async def test_an_error_that_is_not_a_missing_model_is_raised_as_it_is() -> None:
    policy = _policy(NoModelAtFirst(error=ValueError("a bug")))

    with pytest.raises(ValueError, match="a bug"):
        await policy.rule(_deploy(), "t1")

    assert policy.model_wait.tasks() == frozenset()


async def test_a_task_that_stops_while_it_waits_does_not_wait_any_more() -> None:
    notices = NoticeStore()
    policy = _policy(NoModelAtFirst(), notices=notices)
    ruling = asyncio.create_task(policy.rule(_deploy(), "t1"))
    await _until(lambda: "t1" in policy.model_wait.tasks())

    ruling.cancel()
    await asyncio.gather(ruling, return_exceptions=True)

    assert policy.model_wait.tasks() == frozenset()
    assert notices.waiting() == []


@pytest.mark.parametrize(
    ("retry_after", "seconds"),
    [(None, 60.0), (2.0, 2.0), (0.2, 1.0), (3600.0, 60.0)],
    ids=["no time given", "a shorter time", "not below a second", "not above a minute"],
)
def test_north_asks_again_after_a_minute_or_the_providers_shorter_time(retry_after, seconds) -> None:
    error = AllModelsRateLimitedError("no model", retry_after=retry_after)

    assert ModelWait()._seconds(error) == seconds


def test_a_notice_left_from_before_a_restart_goes_at_start() -> None:
    """At start nothing waits. A run that waited is paused, and its notice is not true any more."""
    notices = NoticeStore()
    notices.add(title="The approval model cannot answer", message="old", source="approval", key=NOTICE_KEY)

    ModelWait(notices).forget_old_notice()

    assert notices.waiting() == []


# ── The rest of north sees the wait ───────────────────────────────────────────


async def test_no_card_is_put_to_you_while_an_approval_card_waits_for_the_model() -> None:
    store = ApprovalStore()
    decider = NoModelAtFirst()
    policy = _policy(decider)
    interaction = UserInteraction(store, policy=policy)
    card = Card.new(type=CardType.APPROVAL, task_id="t1", agent="bash", title="Run deploy?", message="npm run deploy")
    decision = asyncio.create_task(interaction.request_decision(card))

    await _until(lambda: decider.calls >= 3)
    assert interaction.tasks_waiting_for_model() == {"t1"}
    assert store.pending() == [] and not interaction.blocked_on_you("t1")

    decider.works = True
    assert (await decision).status == ApprovalDecision.APPROVED
    assert interaction.tasks_waiting_for_model() == frozenset()


def test_an_interaction_with_no_policy_has_no_task_that_waits_for_a_model() -> None:
    assert UserInteraction(ApprovalStore()).tasks_waiting_for_model() == frozenset()


async def test_a_task_that_waits_for_the_approval_model_holds_no_slot_and_is_not_stuck() -> None:
    """The watchdog leaves it alone, as it leaves a task that waits on a card."""
    decider = NoModelAtFirst()
    policy = _policy(decider)
    orchestrator = Orchestrator.__new__(Orchestrator)  # exercise one method, not the whole graph
    orchestrator._approval_store = ApprovalStore()
    orchestrator._interaction = UserInteraction(orchestrator._approval_store, policy=policy)
    orchestrator._active_tasks = {"t1": object(), "t2": object()}
    ruling = asyncio.create_task(policy.rule(_deploy(), "t1"))
    await _until(lambda: "t1" in policy.model_wait.tasks())

    assert orchestrator.is_waiting_on_you("t1") and not orchestrator.is_waiting_on_you("t2")
    assert orchestrator._working_tasks() == 1

    decider.works = True
    await ruling
    assert not orchestrator.is_waiting_on_you("t1")
