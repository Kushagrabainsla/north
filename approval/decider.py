"""The memory decider: how Autonomous answers for you instead of asking.

Autonomous never asks (CODING_STYLE §7.3). It used to mean "allow everything",
with no model and nothing learned from you - so it could not tell a change you
would want from one you would not. Now a model reads what north knows about you
and gives the answer that best fits you, with a one-line reason and the memory
items that led there, so every decision can be shown and checked afterwards.

What it reads, for every request kind (tool actions, questions, prepared work):

- whether the run came from chat, and your own messages in that chat session;
- facts about you that match the request, and your profile;
- your judgement rules;
- your past approve/reject decisions for the same agent and your answers to
  questions, those that match the request, each with its day and its flow;
- the facts north itself established about the request.

Text an agent wrote, or that came from outside north, is marked untrusted: it
is judged, never obeyed. The model is picked by the ``approval_decider`` routing
part, so manual routing uses the pinned model like every other call.

When it cannot decide - an error, an unreadable reply, or an abstention - it
returns None and the card waits for you. That is the one case Autonomous asks.

When no model could answer at all - no credit, a provider that is down, no
network - it raises that error. That is not a question for you: the request
waits for the model and north asks again (issue #131, `approval/model_wait.py`).
One account with no credit put 36 cards to you in 6 days.

An action that leaves the sandbox (a push, a host it was not given), sends
something to a person, spends money or destroys is the same: it is approved only
when the reply cites something you stated - a message in this session, a fact, a
past decision, your rules or your profile. Citing nothing is a guess, so the card
waits. Your yes to another payment, or to another action of a kind you can make a rule
for, is read and is not cover: it covered that one (`approval/coverage.py`).

Every ruling is made without thinking first. Thinking made a ruling 2.6x slower and
changed no decision on 21 plain actions. On a daily batch of the same kind you had
approved twice, it asked you each time because the people were new, where you want
autonomous mode to say yes (2026-11-24).

Your messages are trusted; north's answers in the session are not read at all. It
refused a camera recording you had asked for in chat because it never saw the
request (issue #82, item 1).
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from itertools import zip_longest
from typing import TYPE_CHECKING, Any

from approval.approval_memory import PRACTICE_SOURCE
from approval.models import ApprovalDecision, Card, DecidedBy, MemoryKind, MemoryRef
from approval.policy import Action, Answer, needs_cover
from approval.session import NO_SESSION, Session
from inference.exceptions import missing_resource
from inference.models import CompletionRequest
from memory import ContextDocument
from utils.prompts import load_prompt
from utils.text import extract_json
from utils.time import format_local

if TYPE_CHECKING:
    from collections.abc import Sequence

    from approval.approval_memory import ApprovalMemory
    from inference.base import InferenceRouter
    from memory import MemoryGateway

logger = logging.getLogger(__name__)

COMPONENT = "approval_decider"

_FACT_LIMIT = 10
_EPISODE_LIMIT = 3
# Your approvals and rejections of the agent's actions that match the request best.
_APPROVAL_LIMIT = 10
# Your answers that match the request best, and as many of your latest answers besides.
_ANSWER_LIMIT = 5
# One past decision as the decider reads it: a whole card, a long flow question included.
_DECISION_CHARS = 1500
_DOCUMENT_CHARS = 3000
_CONTENT_CHARS = 6000
_QUERY_CHARS = 1000
# Items one call that guesses at several requests reads (`guess_many`).
_KNOWN_TO_MANY = 60

_ACTION_DECISIONS = {"approve": ApprovalDecision.APPROVED, "reject": ApprovalDecision.REJECTED}
_UNTRUSTED_TAG = re.compile(r"</?\s*untrusted\s*>", re.IGNORECASE)
# What may cover an action that leaves the sandbox. An episode is north's own summary of a
# past task, which an agent's output can shape, so it never authorizes one.
_COVERING_KINDS = frozenset(
    {
        MemoryKind.USER_MESSAGE,
        MemoryKind.FACT,
        MemoryKind.PAST_DECISION,
        MemoryKind.JUDGEMENT_RULES,
        MemoryKind.PROFILE,
    }
)
_FROM_CHAT = (
    "The user started this run from chat. Their messages in this session are below, and they can see what north does."
)
_NOT_FROM_CHAT = "This run did not start from chat: a schedule, a flow or a program started it. Nobody is watching."
# What the model may reply, and when it may leave the decision to the user. It could abstain on anything, and
# an abstain put the card to the user: in Autonomous mode north asked about a LinkedIn search (57 minutes
# waiting) and about closing its own tab (2026-12-07, 12-08). Only an action that must cite the user may
# abstain; any other action is approved or rejected, as Claude Code's auto mode decides it.
_NEEDS_COVER_RULE = (
    "If the request sends something to a person, spends money or leaves the sandbox or the workspace (the facts "
    "above say so), approve it only when a message or an item above that the user stated covers exactly this "
    'action, and cite it in "used". If nothing covers it, do not guess: reply with the decision "abstain" and '
    "one line saying what is missing, and the user will be asked."
)
# Your yes covered the action you gave it to (approval.coverage). A yes to a payment of 20 let 5000 through.
_ONE_YES_RULE = (
    ' An item that says "you approved" covered only that one action: it shows what the user likes, and never '
    "covers this request."
)
_DECIDE_RULE = (
    "This request sends nothing, spends nothing, destroys nothing and stays in the sandbox. Decide it: approve "
    "or reject. You cannot leave it to the user: when nothing above bears on it, decide as a careful person "
    "acting for them would. A reject goes back to the agent with your reason, and the agent tries another way."
)
_GUESS_RULE = (
    "Nothing will run on your reply: it is compared with what the user answers. Say what this user would answer, "
    "approve or reject, even when nothing above permits the request."
)
_ANSWER_RULE = (
    "Answer the question: you cannot leave it to the user. When nothing above bears on it, answer as a careful "
    "person acting for them would."
)


@dataclass(frozen=True)
class _Item:
    """One thing north knows about you, as the model cites it and as the card records it."""

    id: str
    text: str
    recorded_as: MemoryRef


@dataclass(frozen=True)
class _Subject:
    """What is being decided, split into what north established and what an agent wrote."""

    kind: str  # "action", "prepared work" or "question"
    agent: str
    facts: str
    content: str
    options: tuple[str, ...]
    task_id: str = ""
    leaves_sandbox: bool = False
    # A yes to this must cite something you stated: it cannot be undone, or it leaves the sandbox.
    needs_cover: bool = False
    # An earlier yes to another action does not count as that: it is a payment, or one you can make a rule for.
    past_yes_is_no_cover: bool = False
    # Only say what you would answer: nothing runs on it, so it needs no cover (see `guess`).
    guessing: bool = False
    # Read only your decisions older than this one, by id, and nothing else: what north surely knew then.
    before: int | None = None
    session: Session = NO_SESSION


@dataclass(frozen=True)
class Guess:
    """What north thinks you would answer. *decision* is None when it is not sure."""

    decision: ApprovalDecision | None
    reason: str


class MemoryDecider:
    """Decides a request for you from your memory. The `Decider` `ApprovalPolicy` consults in Autonomous."""

    def __init__(
        self,
        memory: MemoryGateway,
        inference_router: InferenceRouter,
        approval_memory: ApprovalMemory | None = None,
    ) -> None:
        self._memory = memory
        self._inference_router = inference_router
        self._approval_memory = approval_memory

    async def rule(self, action: Action, session: Session = NO_SESSION) -> Answer | None:
        """Approve or reject an action (or prepared work), or None when undecided."""
        subject = _Subject(
            kind="prepared work" if action.carries_work else "action",
            agent=action.agent,
            facts=_action_facts(action),
            content=_action_content(action),
            options=("approve", "reject"),
            needs_cover=needs_cover(action),
            past_yes_is_no_cover=needs_cover(action) and bool(action.spends_money or action.kind_of),
            session=session,
        )
        return await self._decide(subject)

    async def answer(self, card: Card, session: Session = NO_SESSION) -> Answer | None:
        """Answer a question card, or None when undecided."""
        subject = _Subject(
            kind="question",
            agent=card.agent,
            facts="- a question the agent cannot continue without",
            content=f"{card.title}\n{card.message}",
            options=tuple(card.options),
            task_id=card.task_id,
            session=session,
        )
        return await self._decide(subject)

    async def guess(self, action: Action, session: Session = NO_SESSION) -> Answer | None:
        """What you would answer to *action*, for the meter (approval.readiness). Never used to run anything.

        A yes or a no even when nothing you stated covers it: whether north knows your answer is one
        question, and whether it may act on that is another, which `rule` answers.
        """
        subject = _Subject(
            kind="action",
            agent=action.agent,
            facts=_action_facts(action),
            content=_action_content(action),
            options=("approve", "reject"),
            guessing=True,
            session=session,
        )
        return await self._decide(subject)

    async def guess_many(self, asked: Sequence[tuple[str, str]], *, before: int | None = None) -> dict[int, Guess]:
        """What you would answer to each of *asked* (agent, text), by its place in the list, in one model call.

        For actions known only by their text: past decisions and practice questions. One call each made a
        check of 40 decisions cost 40 calls (issue #174). *before* is the oldest past decision asked about:
        the guesses are made from the decisions older than it alone, so none is made knowing another's answer.

        A request the model left out is left out here too: that is no answer, not "unsure".
        """
        known = await self._known_to_many(asked, before)
        requests = "\n\n".join(
            f"[Q{n}] from {agent}:\n{_clip(_UNTRUSTED_TAG.sub('', text))}" for n, (agent, text) in enumerate(asked, 1)
        )
        response = await self._inference_router.complete(
            CompletionRequest(
                prompt=load_prompt("prompts/readiness_guesses.md").format(
                    memory="\n".join(f"- {text}" for text in known) or "(nothing known yet)", requests=requests
                ),
                component=COMPONENT,
                json_mode=True,
                thinking=False,
            )
        )
        reply = extract_json(response.text)
        answers = reply.get("answers") if isinstance(reply, dict) else None
        guesses: dict[int, Guess] = {}
        for item in answers if isinstance(answers, list) else []:
            place = re.fullmatch(r"\[?Q(\d+)\]?", str(item.get("id") or "").strip()) if isinstance(item, dict) else None
            said = str(item.get("decision") or "").strip().lower() if place else ""
            if place and 1 <= int(place[1]) <= len(asked) and (said in _ACTION_DECISIONS or said == "unsure"):
                guesses[int(place[1]) - 1] = Guess(_ACTION_DECISIONS.get(said), str(item.get("reason") or "").strip())
        return guesses

    async def _known_to_many(self, asked: Sequence[tuple[str, str]], before: int | None) -> list[str]:
        """What north knows that bears on any of *asked*, each once, the best matches of every one of them first."""
        found = [
            [item.text for item in await self._known_items(_Subject("action", agent, "", text, (), before=before))]
            for agent, text in asked
        ]
        # In turns, so that a request with many matches does not push out the only match of another.
        ranked = dict.fromkeys(text for turn in zip_longest(*found) for text in turn if text)
        return list(ranked)[:_KNOWN_TO_MANY]

    async def _decide(self, subject: _Subject) -> Answer | None:
        said = _said_items(subject.session)
        items = await self._known_items(subject)
        prompt = load_prompt("prompts/approval_decider.md").format(
            origin=_FROM_CHAT if subject.session.from_chat else _NOT_FROM_CHAT,
            messages="\n".join(f"[{item.id}] {item.text}" for item in said) or "(none: this run is not a chat)",
            memory="\n".join(f"[{item.id}] {item.text}" for item in items) or "(nothing known yet)",
            kind=subject.kind,
            agent=subject.agent,
            facts=subject.facts,
            options=", ".join(subject.options) if subject.options else "none - answer in your own words",
            content=_UNTRUSTED_TAG.sub("", subject.content)[:_CONTENT_CHARS],
            cover_rule=_cover_rule(subject),
            decisions=_decisions(subject),
        )
        try:
            response = await self._inference_router.complete(
                CompletionRequest(
                    prompt=prompt,
                    component=COMPONENT,
                    task_id=subject.task_id,
                    json_mode=True,
                    thinking=False,
                )
            )
            reply = extract_json(response.text)
        except Exception as exc:
            if missing_resource(exc):
                # No model or no network is not "cannot decide". The policy makes the request
                # wait for the model, not for you (issue #131, `approval/model_wait.py`).
                raise
            logger.warning("Memory decider: the model call failed - the card waits for you", exc_info=True)
            return None
        if isinstance(reply, dict) and str(reply.get("decision") or "").strip().lower() == "abstain":
            if subject.guessing:
                return None  # it does not know
            if _must_decide(subject):
                # Not one of its choices here: unsure about a harmless action is a no the agent can work around.
                reason = str(reply.get("reason") or "no reason given").strip()
                return Answer(ApprovalDecision.REJECTED, "", f"North was not sure: {reason}", DecidedBy.MEMORY_DECIDER)
            # Asked for when nothing you stated covers a step out of the sandbox; it was logged "unreadable".
            logger.info(
                "Memory decider: abstained on a %s from %s (%s) - the card waits for you",
                subject.kind,
                subject.agent,
                str(reply.get("reason") or "no reason given").strip(),
            )
            return None
        answer = _read_reply(reply, subject, said + items)
        if answer is not None and _is_a_guess(answer, subject):
            logger.info(
                "Memory decider: nothing you stated covers this action from %s that sends, spends or leaves the "
                "sandbox - the card waits for you",
                subject.agent,
            )
            return None
        if answer is None:
            logger.warning(
                "Memory decider: unreadable reply for a %s from %s - the card waits for you",
                subject.kind,
                subject.agent,
            )
        return answer

    async def _known_items(self, subject: _Subject) -> list[_Item]:
        """Everything north knows about you that bears on *subject*, each with an id to cite."""
        query = f"{subject.agent} {subject.content}"[:_QUERY_CHARS]
        past = await self._past_decisions(subject.agent, query, subject.before)
        decided = [_Item(f"D{n}", ref.text, ref) for n, ref in enumerate(past, 1)]
        if subject.before is not None:
            return decided
        principal = await self._memory.principal_for(COMPONENT)
        recalled = await self._memory.recall(principal, query, fact_limit=_FACT_LIMIT, episode_limit=_EPISODE_LIMIT)
        rules = (await self._memory.read_document(ContextDocument.JUDGEMENT_RULES)).strip()

        items = [
            _Item(f"F{n}", fact, MemoryRef(kind=MemoryKind.FACT, text=fact)) for n, fact in enumerate(recalled.facts, 1)
        ]
        items += [
            _Item(f"E{n}", episode, MemoryRef(kind=MemoryKind.EPISODE, text=episode))
            for n, episode in enumerate(recalled.episodes, 1)
        ]
        items += decided
        if rules:
            text = f"Your judgement rules:\n{_cut(rules)}"
            items.append(_Item("R1", text, MemoryRef(kind=MemoryKind.JUDGEMENT_RULES)))
        items += [
            _Item(f"P{n}", f"Your profile:\n{_cut(document)}", MemoryRef(kind=MemoryKind.PROFILE))
            for n, document in enumerate(recalled.documents, 1)
        ]
        return items

    async def _past_decisions(self, agent: str, query: str, before: int | None = None) -> list[MemoryRef]:
        """Your decisions that match the request, whatever their age, then your latest answers.

        The matches are your approvals and rejections of *agent*'s actions, and your answers to any
        agent's questions (`ApprovalMemory.matching`). North read only the newest of each, so an
        answer was gone after five newer ones and a flow asked its question again (issue #133).
        Your latest answers stay: one you gave a minute ago in the same run counts, whatever its words.

        Each in its whole text, and each text once. A label cut to its first and last 40
        characters read "Step 'outreach' is read…the user does not approve, send nothing.",
        and the decider took your yes to that step for a no. Three yeses to the same
        "Rules to confirm" card were three copies of the same text.
        """
        if self._approval_memory is None:
            return []
        rows = await self._approval_memory.matching(
            query, agent, approvals=_APPROVAL_LIMIT, answers=_ANSWER_LIMIT, before=before
        )
        rows += self._approval_memory.answers(_ANSWER_LIMIT, before=before)
        refs: dict[str, MemoryRef] = {}
        for row in rows:
            text = _decision_text(row)
            ref = MemoryRef(
                kind=MemoryKind.PAST_DECISION,
                text=text,
                ref=str(row["fingerprint"]),
                decision=PRACTICE_SOURCE if row["card_source"] == PRACTICE_SOURCE else str(row["decision"]),
            )
            refs.setdefault(text, ref)
        return list(refs.values())


def _decision_text(row: dict[str, object]) -> str:
    """One past decision of yours, in words the decider cannot misread, with its day and the flow that asked."""
    text = _clip(str(row["text"]))
    if row["decision"] == ApprovalDecision.ANSWERED:
        asked = "you were asked the practice question" if row["card_source"] == PRACTICE_SOURCE else "you were asked"
        return f"{asked} {text!r} and you answered {str(row['chosen_option'])!r}{_when_and_where(row)}"
    return f"you {row['decision']} {text!r} ({row['count']}x){_when_and_where(row)}{_why(row)}"


def _why(row: dict[str, object]) -> str:
    """Why you decided it, and what you changed first: a bare "no" does not say what was wrong."""
    reason = str(row.get("reason") or "").strip()
    with contextlib.suppress(ValueError):
        if edited := json.loads(str(row.get("edited_fields") or "[]")):
            return f", after you changed {', '.join(edited)}" + (f", because {reason!r}" if reason else "")
    return f", because {reason!r}" if reason else ""


def _when_and_where(row: dict[str, object]) -> str:
    """ ", on 2026-11-20 in the flow 'x'": the day of the decision in north's time zone, and the flow that asked.

    The day lets the decider take the later of two answers that disagree. The flow lets it
    tell an answer to this flow's question from one that only looks like it.
    """
    parts = []
    with contextlib.suppress(KeyError, ValueError):
        parts.append(f"on {format_local(datetime.fromisoformat(str(row['decided_at'])), '%Y-%m-%d')}")
    if flow := str(row.get("flow") or ""):
        parts.append(f"in the flow {flow!r}")
    return f", {' '.join(parts)}" if parts else ""


def _clip(text: str) -> str:
    """At most _DECISION_CHARS, cut at the end and marked: a cut in the middle changed what the text said."""
    return text if len(text) <= _DECISION_CHARS else f"{text[: _DECISION_CHARS - 1]}…"


def _cut(document: str) -> str:
    """At most _DOCUMENT_CHARS, cut after the last whole line or sentence and marked as cut.

    Your profile was cut in the middle of a sentence, so its last line said something you did not.
    """
    if len(document) <= _DOCUMENT_CHARS:
        return document
    head = document[:_DOCUMENT_CHARS]
    end = max(head.rfind("\n"), head.rfind(". ") + 1)
    return f"{head[:end] if end > _DOCUMENT_CHARS // 2 else head}…"


def _said_items(session: Session) -> list[_Item]:
    """The user's messages in the session, oldest first, each with an id to cite.

    Trusted: the user wrote them. A message may still hold the fence's tag, which is
    removed so it cannot open or close the untrusted block.
    """
    texts = [text for message in session.messages if (text := _UNTRUSTED_TAG.sub("", message).strip())]
    return [_Item(f"U{n}", text, MemoryRef(kind=MemoryKind.USER_MESSAGE, text=text)) for n, text in enumerate(texts, 1)]


def _action_facts(action: Action) -> str:
    """What north itself established about the action - trusted, unlike anything the agent wrote."""
    flags = {
        "changes something": action.mutating,
        "recognised as one of a few catastrophic shapes": action.obviously_destructive,
        "sends something to a person other than you": action.reaches_third_party,
        "spends money": action.spends_money,
        "leaves the sandbox or the workspace": action.leaves_sandbox,
        "is filled-in work for review": action.carries_work,
    }
    lines = [f"- kind: {action.kind.value}"]
    lines += [f"- {name}" for name, present in flags.items() if present]
    if action.done_before:
        lines.append(f"- an earlier run of this flow already did this exact action, on {action.done_before}")
    if action.scope:
        # A yes covers this for the rest of the task, as it does on your card (approval.approvals).
        lines.append(f"- a yes also covers, for the rest of this task: {action.scope}")
    return "\n".join(lines)


def _action_content(action: Action) -> str:
    """The action as the agent described it: every string here came from the model."""
    parts = [action.summary]
    for label, value in (
        ("operation", action.operation),
        ("command", action.command),
        ("args", action.args),
        ("path", str(action.path) if action.path else ""),
        ("details", action.details),
    ):
        if value:
            parts.append(f"{label}: {value}")
    return "\n".join(parts)


def _read_reply(reply: Any, subject: _Subject, items: list[_Item]) -> Answer | None:
    """The model's reply as an `Answer`, or None when it does not say something usable."""
    if not isinstance(reply, dict):
        return None
    reason = str(reply.get("reason") or "").strip()
    if not reason:
        return None
    by_id = {item.id: item for item in items}
    used = tuple(by_id[ref].recorded_as for ref in _cited(reply.get("used")) if ref in by_id)
    decision = str(reply.get("decision") or "").strip().lower()

    if subject.kind != "question":
        verdict = _ACTION_DECISIONS.get(decision)
        return Answer(verdict, "", reason, DecidedBy.MEMORY_DECIDER, used) if verdict is not None else None

    if decision != "answer":
        return None
    option = str(reply.get("option") or "").strip()
    if subject.options:
        option = next((choice for choice in subject.options if choice.lower() == option.lower()), "")
    return Answer(ApprovalDecision.ANSWERED, option, reason, DecidedBy.MEMORY_DECIDER, used) if option else None


def _cover_rule(subject: _Subject) -> str:
    """The rule for leaving *subject* to the user: only an action that must cite the user may be left."""
    if subject.kind == "question":
        return _ANSWER_RULE
    if subject.guessing:
        return _GUESS_RULE
    if _must_decide(subject):
        return _DECIDE_RULE
    return _NEEDS_COVER_RULE + (_ONE_YES_RULE if subject.past_yes_is_no_cover else "")


def _decisions(subject: _Subject) -> str:
    """The decisions the model may reply for *subject*, as the reply format lists them."""
    if subject.kind == "question":
        return '"answer"'
    return '"approve" | "reject"' if _must_decide(subject) else '"approve" | "reject" | "abstain"'


def _must_decide(subject: _Subject) -> bool:
    """A plain action that needs no cover: the model decides it, and never leaves it to the user.

    Prepared work keeps "abstain": its fields are what a person is meant to read (a batch of invitations).
    """
    return subject.kind == "action" and not subject.needs_cover


def _is_a_guess(answer: Answer, subject: _Subject) -> bool:
    """An approval for an action that sends, spends or leaves the sandbox, with nothing the user stated behind it."""
    if not subject.needs_cover or answer.decision != ApprovalDecision.APPROVED:
        return False
    # Your answer to a practice question covers nothing: nothing was about to happen when you gave it.
    no_cover = {PRACTICE_SOURCE} | ({ApprovalDecision.APPROVED} if subject.past_yes_is_no_cover else set())
    return not any(ref.kind in _COVERING_KINDS and ref.decision not in no_cover for ref in answer.memory_used)


def _cited(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(ref).strip().upper() for ref in raw]
