"""How well north knows you: a hidden guess at each card, compared with your answer (issue #174).

The score is what you decide to trust Autonomous on, so what matters most here is what it must
not do: count a guess that could have known your answer, look ready when north only ever says
yes, or allow anything.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

from approval.approval_memory import PRACTICE_SOURCE, ApprovalMemory
from approval.approvals import Approvals, Request
from approval.decider import MemoryDecider
from approval.interaction import UserInteraction
from approval.models import ApprovalDecision, Card, CardType
from approval.policy import Action, ActionKind, ApprovalPolicy
from approval.readiness import PAYMENTS, Readiness, _score, area_of
from approval.store import ApprovalStore
from config.approval_mode import ApprovalMode
from inference.exceptions import ProviderAuthError
from inference.models import CompletionRequest, CompletionResponse
from memory import MemoryContext, MemoryPrincipal
from tests.conftest import MockInferenceRouter

YES, NO = ApprovalDecision.APPROVED, ApprovalDecision.REJECTED


class _Memory:
    async def principal_for(self, name: str, domain=None, workspace: str = "") -> MemoryPrincipal:
        return MemoryPrincipal(name=name, domain=domain, allowed_domains=frozenset())

    async def recall(self, principal, query, *, fact_limit=15, episode_limit=3) -> MemoryContext:
        return MemoryContext(facts=["a fact learned later"])

    async def read_document(self, doc) -> str:
        return "a rule written later"


class _Model(MockInferenceRouter):
    """Answers the decider with *guess*, and the question writer with one question for each area named."""

    def __init__(self, guess: str = "approve", areas: tuple[str, ...] = ()) -> None:
        self.guess = guess
        self.areas = areas
        self.leaves_out = ""
        self.error: Exception | None = None
        self.may_answer = asyncio.Event()
        self.may_answer.set()
        self.requests: list[CompletionRequest] = []

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.requests.append(request)
        await self.may_answer.wait()
        if self.error is not None:
            raise self.error
        reply: dict[str, object] = {"decision": self.guess, "reason": "because", "used": ["D1"]}
        if "## The requests" in request.prompt:
            ids = [found for found in re.findall(r"\[(Q\d+)\] from", request.prompt) if found != self.leaves_out]
            reply = {"answers": [{"id": found, "decision": self.guess, "reason": "because"} for found in ids]}
        elif request.component == "readiness_questions":
            reply = {"questions": [{"area": area, "question": f"May north do x in {area}?"} for area in self.areas]}
        return CompletionResponse(text=json.dumps(reply), model_used="m", tokens_in=1, tokens_out=1, cost_usd=0.0)


class _World:
    """The real store, decider, policy and approval layer, with a scripted model."""

    def __init__(self, tmp_path: Path, model: _Model, mode: ApprovalMode = ApprovalMode.ASK) -> None:
        self.model = model
        self.choice = "p:one"
        self.memory = ApprovalMemory(tmp_path / "m.db")
        decider = MemoryDecider(_Memory(), model, self.memory)
        self.readiness = Readiness(self.memory, decider, model, lambda: self.choice)
        self.store = ApprovalStore(tmp_path / "a.db")
        policy = ApprovalPolicy(mode_provider=lambda: mode, approval_memory=self.memory, decider=decider)
        interaction = UserInteraction(self.store, policy=policy)
        self.approvals = Approvals(policy, interaction, readiness=self.readiness)

    async def ask(self, action: Action, decision: str, *, wait_for_guess: bool = True) -> Card:
        """Put *action* to the user, who answers *decision* once north has guessed (or before it could)."""
        waiting = asyncio.create_task(self.approvals.decide(Request(action, "t", action.summary), task_id="t1"))
        while not (pending := self.store.pending()):
            await asyncio.sleep(0.01)
        if wait_for_guess:
            await self.settle()
        card = pending[0]
        self.memory.record(card.agent, card.action_key, decision, card=card)
        self.store.resolve(card.id, decision)
        await waiting
        self.model.may_answer.set()
        await self.settle()
        return card

    async def settle(self) -> None:
        while self.readiness._tasks:
            await asyncio.gather(*self.readiness._tasks)

    async def check(self) -> dict:
        self.readiness.check()
        await self.settle()
        return self.readiness.status()

    def area(self, name: str) -> dict:
        return next(area for area in self.readiness.status()["areas"] if area["area"] == name)


def _run(command: str, **facts) -> Action:
    return Action(agent="bash", kind=ActionKind.SHELL_COMMAND, summary=command, command=command, **facts)


def _past(memory: ApprovalMemory, text: str, decision: str, agent: str = "bash", **card) -> None:
    kept = Card.new(type=CardType.APPROVAL, agent=agent, title="Run", message=text, **card)
    memory.record(agent, text, decision, card=kept)


@pytest.mark.parametrize("mode", [ApprovalMode.ASK, ApprovalMode.SAFE])
async def test_north_guesses_before_you_answer_and_the_two_are_compared(tmp_path: Path, mode: ApprovalMode) -> None:
    world = _World(tmp_path, _Model("approve"), mode)

    await world.ask(_run("make a"), YES)
    await world.ask(_run("make b"), NO)

    area = world.area("Commands")
    assert (area["handled"], area["compared"]) == (2, 2)
    assert (area["yeses_known"], area["yeses"], area["noes_caught"], area["noes"]) == (1, 1, 0, 1)


async def test_the_card_never_shows_the_guess(tmp_path: Path) -> None:
    """Seen first, it would sway the answer it is compared with."""
    world = _World(tmp_path, _Model("reject"))

    card = await world.ask(_run("make a"), YES)

    assert "because" not in card.model_dump_json() and "reject" not in card.message


async def test_a_guess_saved_after_your_answer_does_not_count(tmp_path: Path) -> None:
    world = _World(tmp_path, _Model("approve"))
    world.model.may_answer.clear()

    await world.ask(_run("make a"), YES, wait_for_guess=False)

    assert world.model.requests, "north did start to guess"

    area = world.area("Commands")
    assert (area["handled"], area["compared"]) == (1, 0)


@pytest.mark.parametrize(("said", "known"), [("approve", 1), ("unsure", 0)])
async def test_knowing_your_answer_to_a_send_is_not_leave_to_send(tmp_path: Path, said: str, known: int) -> None:
    """A past yes never covers a send. Scored on that, an area of sends could never be known."""
    world = _World(tmp_path, _Model(said))
    send = Action(
        agent="gh", kind=ActionKind.GITHUB, summary="merge 1", leaves_sandbox=True, kind_of="gh merge in /x/n"
    )
    _past(world.memory, "merge 0", YES, agent="gh", kind_of="gh merge in /x/n")

    await world.ask(send, YES)
    await world.check()

    assert (world.area("n")["compared"], world.area("n")["yeses_known"]) == (2, 2 * known)


async def test_no_model_never_holds_up_the_card(tmp_path: Path) -> None:
    model = _Model()
    model.error = ProviderAuthError("no credit")
    world = _World(tmp_path, model)

    await world.ask(_run("make a"), YES)

    assert world.area("Commands")["compared"] == 0


@pytest.mark.parametrize("mode", [ApprovalMode.AUTONOMOUS, ApprovalMode.YOLO])
async def test_the_modes_that_answer_for_you_make_no_guess(tmp_path: Path, mode: ApprovalMode) -> None:
    world = _World(tmp_path, _Model("approve"), mode)

    await world.approvals.decide(Request(_run("make a"), "t", "m"), task_id="t1")
    await world.settle()

    assert world.readiness.status()["areas"] == []


async def test_a_payment_is_counted_and_never_guessed(tmp_path: Path) -> None:
    world = _World(tmp_path, _Model("approve"))
    pay = Action(agent="browser", kind=ActionKind.BROWSER, summary="Pay", operation="click", spends_money=True)

    await world.ask(pay, YES)
    await world.check()

    area = world.area(PAYMENTS)
    assert (area["handled"], area["compared"], area["standing"]) == (1, 0, "rules only")
    assert world.model.requests == []


async def test_past_decisions_are_guessed_several_in_one_call(tmp_path: Path) -> None:
    """One call each made the first check cost about 50."""
    world = _World(tmp_path, _Model("approve", areas=("Commands",)))
    for n in range(45):
        _past(world.memory, f"make target {n}", YES)

    status = await world.check()

    assert (status["done"], status["total"], world.area("Commands")["compared"]) == (40, 40, 40)
    assert len(world.model.requests) == 6  # 4 for the decisions, 1 writes the questions, 1 guesses at them


async def test_a_past_decision_is_guessed_only_from_older_ones(tmp_path: Path) -> None:
    """With the later answers in view, or those of the same call, north would score itself on what it was told."""
    world = _World(tmp_path, _Model("reject"))
    for n in range(12):
        _past(world.memory, f"make target-{n}.", YES if n % 2 else NO)

    await world.check()

    # The two calls run side by side, so they are told apart by what they ask about.
    calls = [r.prompt.split("## The requests") for r in world.model.requests if "## The requests" in r.prompt]
    first, second = sorted(calls, key=lambda call: "target-10." in call[1])
    assert "(nothing known yet)" in first[0]
    assert "target-0." in first[1] and "target-9." in first[1] and "target-10." not in first[1]
    assert "target-9." in second[0] and "target-10." not in second[0] and "target-11." not in second[0]
    assert "approved" not in second[1].split("</untrusted>")[0]
    assert "learned later" not in second[0] and "written later" not in second[0]


async def test_a_decision_the_model_left_out_is_asked_about_again(tmp_path: Path) -> None:
    """It is no answer. Kept as "unsure" it would count against north for good."""
    world = _World(tmp_path, _Model("approve"))
    for n in range(3):
        _past(world.memory, f"make {n}", YES)
    world.model.leaves_out = "Q2"

    await world.check()
    assert world.area("Commands")["compared"] == 2

    world.model.leaves_out = ""
    await world.check()
    assert world.area("Commands")["compared"] == 3


async def test_a_repeat_and_a_withdrawn_decision_are_not_counted(tmp_path: Path) -> None:
    world = _World(tmp_path, _Model())
    for _ in range(3):
        _past(world.memory, "make one", YES)
    _past(world.memory, "make two", YES)
    fingerprint = next(row["fingerprint"] for row in world.memory.all_decisions() if "two" in row["signature"])
    world.memory.forget(fingerprint)

    assert world.area("Commands")["handled"] == 1


async def test_a_new_model_starts_the_score_again_and_says_so(tmp_path: Path) -> None:
    world = _World(tmp_path, _Model())
    _past(world.memory, "make one", YES)
    assert (await world.check())["model_changed"] is False

    world.choice = "p:two"

    assert world.readiness.status()["model_changed"] is True
    assert world.area("Commands")["compared"] == 0


async def test_a_check_that_no_model_answers_says_so(tmp_path: Path) -> None:
    world = _World(tmp_path, _Model())
    world.model.error = ProviderAuthError("no credit")
    _past(world.memory, "make one", YES)

    status = await world.check()

    assert (status["checking"], status["error"], status["checked_at"]) == (False, "No model could answer.", "")


def _rows(*counts: tuple[str, str, int]) -> list[dict]:
    return [{"decision": decision, "guess": guess} for decision, guess, count in counts for _ in range(count)]


@pytest.mark.parametrize(
    ("rows", "standing"),
    [
        (_rows((YES, YES, 25), (NO, NO, 5)), "ready"),
        (_rows((YES, YES, 25), (NO, "unsure", 5)), "ready"),  # it would not have said yes
        (_rows((YES, YES, 25), (NO, NO, 4), (NO, YES, 1)), "ready"),
        (_rows((YES, YES, 25), (NO, NO, 3), (NO, YES, 2)), "learning"),
        (_rows((YES, YES, 25), (NO, YES, 5)), "learning"),  # always yes
        (_rows((YES, NO, 5), (NO, NO, 45)), "learning"),  # always no
        (_rows((YES, "unsure", 25), (NO, "unsure", 25)), "learning"),  # never sure
        (_rows((YES, YES, 50)), "too few"),  # it never saw a no
        (_rows((YES, YES, 20), (NO, NO, 5)), "too few"),
        (_rows((YES, "", 50), (NO, "", 50)), "too few"),  # nothing was guessed
    ],
)
def test_ready_takes_enough_decisions_and_both_answers_right(rows: list[dict], standing: str) -> None:
    assert _score("x", rows)["standing"] == standing


def test_it_says_what_is_missing() -> None:
    assert _score("x", _rows((YES, YES, 25), (NO, NO, 4)))["needs"] == "1 more decision to test on, 1 more no"


def test_only_your_latest_decisions_count() -> None:
    old_misses = _rows((NO, YES, 40))
    assert _score("x", _rows((YES, YES, 45), (NO, NO, 5)) + old_misses)["standing"] == "ready"


@pytest.mark.parametrize(
    ("facts", "area"),
    [
        ({"flow": "outreach", "kind": "gh pr_merge in /code/north"}, "outreach"),
        ({"kind": "gh pr_merge in /code/north", "agent": "gh"}, "north"),
        ({"kind": 'browser Click "Send" on www.linkedin.com in profile p (1)', "agent": "browser"}, "linkedin.com"),
        ({"text": "open https://www.shop.test/cart", "agent": "browser"}, "shop.test"),
        ({"spends": 1, "flow": "outreach"}, PAYMENTS),
        ({}, "Commands"),
        ({"agent": "some_tool"}, "Some tool"),
    ],
)
def test_the_area_is_the_flow_then_the_repository_then_the_website(facts: dict, area: str) -> None:
    assert area_of({"spends": 0, "flow": "", "kind": "", "text": "make", "agent": "bash"} | facts) == area


async def test_a_practice_question_hides_the_guess_until_you_answer(tmp_path: Path) -> None:
    world = _World(tmp_path, _Model("approve", areas=("Commands", "an area it made up")))
    _past(world.memory, "make one", YES)

    [question] = (await world.check())["questions"]
    assert "guess" not in question and "why" not in question

    answered = world.readiness.answer(question["id"], yes=False, reason="too loud")
    assert (answered["answer"], answered["guess"], answered["why"]) == (NO, YES, "because")
    assert world.readiness.answer(question["id"], yes=True) is None  # one answer to each


async def test_a_practice_answer_teaches_north_and_leaves_the_score_alone(tmp_path: Path) -> None:
    world = _World(tmp_path, _Model("approve", areas=("Commands",)))
    _past(world.memory, "make one", YES)
    [question] = (await world.check())["questions"]
    before = world.readiness.status()["areas"]

    world.readiness.answer(question["id"], yes=False, reason="too loud")

    assert world.readiness.status()["areas"] == before
    assert world.memory.answers(5)[0]["chosen_option"] == "No: too loud"
    assert world.readiness.take_back(question["id"]) is True
    assert world.memory.answers(5) == []
    assert "guess" not in world.readiness.status()["questions"][0]
    assert world.readiness.take_back(question["id"]) is False


async def test_a_practice_yes_never_covers_a_real_send(tmp_path: Path) -> None:
    """You said it of an invented case. In Autonomous it must not send anything for you."""
    world = _World(tmp_path, _Model("approve"), ApprovalMode.AUTONOMOUS)
    asked = Card.new(type=CardType.QUESTION, agent="mail", title="Practice question", message="send?")
    asked = asked.model_copy(update={"source": PRACTICE_SOURCE})
    world.memory.record("mail", "", ApprovalDecision.ANSWERED, card=asked, chosen_option="Yes")
    send = Action(agent="mail", kind=ActionKind.MCP, summary="send a mail", reaches_third_party=True)

    waiting = asyncio.create_task(world.approvals.decide(Request(send, "t", "m"), task_id="t1"))
    while not (pending := world.store.pending()):
        assert not waiting.done(), "it was decided without the user"
        await asyncio.sleep(0.01)

    assert "practice question" in world.model.requests[0].prompt
    world.store.resolve(pending[0].id, NO)
    await waiting
