"""The cards a task waits in: which ones they are, and that they close when the task ends (issue #133).

A scheduled run that asked a question waited in its card. The next day's run asked again on a
second card. The flow runner now ends the older run, and it uses these two methods to do so.
"""

from __future__ import annotations

from approval.interaction import UserInteraction
from approval.models import ApprovalDecision, Card, CardType
from approval.store import ApprovalStore


def _card(task_id: str, *, blocking: bool = True, source: str = "") -> Card:
    return Card.new(
        type=CardType.QUESTION,
        agent="north",
        title="North - Question",
        message="Which topics do you want?",
        task_id=task_id,
        blocking=blocking,
        source=source,
    )


def _interaction(*cards: Card) -> tuple[UserInteraction, ApprovalStore]:
    store = ApprovalStore()
    for card in cards:
        store.add(card)
    return UserInteraction(store), store


def test_a_task_waits_in_a_question_it_asked() -> None:
    interaction, _ = _interaction(_card("job-1"))

    assert interaction.blocked_on_you("job-1")
    assert not interaction.blocked_on_you("job-2")


def test_a_task_does_not_wait_in_work_it_left_for_you() -> None:
    interaction, _ = _interaction(_card("job-1", blocking=False, source="agent:north"))

    assert not interaction.blocked_on_you("job-1")


def test_a_task_does_not_wait_in_a_report_of_what_stopped() -> None:
    interaction, _ = _interaction(_card("job-1", source="flow-run-stopped"))

    assert not interaction.blocked_on_you("job-1")


def test_a_task_does_not_wait_in_a_card_you_answered() -> None:
    question = _card("job-1")
    interaction, store = _interaction(question)

    store.resolve(question.id, ApprovalDecision.ANSWERED, chosen_option="World models")

    assert not interaction.blocked_on_you("job-1")


def test_release_closes_the_cards_the_task_waited_in_and_keeps_the_rest() -> None:
    question, left_for_you, other_task = _card("job-1"), _card("job-1", blocking=False), _card("job-2")
    interaction, store = _interaction(question, left_for_you, other_task)

    interaction.release("job-1")

    assert store.get(question.id).status == ApprovalDecision.TASK_ENDED
    assert sorted(card.id for card in store.pending()) == sorted([left_for_you.id, other_task.id])
    assert not interaction.blocked_on_you("job-1")
