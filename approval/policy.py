"""The single place that decides whether north acts without asking.

Before this module the decision lived in seven places: `is_instantly_safe` and
an allowlist check inside BashTool, an allowlist check inside the git tool, another
inside PatchFileTool, and three more in JudgementFilter (autonomous approves
everything, auto replays a learned decision, an LLM answers at high confidence).
Nothing could answer "what will north do without asking me?", and the LLM tier
had no mode check at all - so it auto-approved in `interactive`, the default.

The split is now: **a tool describes what it is about to do; this module rules
on it.** Tools keep the knowledge that is genuinely theirs - bash knows whether
a command chains or redirects, git knows whether an action mutates, patch_file
knows whether a path is inside the workspace - and express it as facts on an
`Action`. They no longer read the approval mode or reach for a policy.

Every ruling names the rule that produced it, so an action that ran without
asking can still be shown afterwards. An auto-approval nobody can see is
indistinguishable from one that never happened.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from approval.model_wait import ModelWait
from approval.models import ApprovalDecision, DecidedBy, MemoryRef
from approval.session import NO_SESSION, Session, SessionReader
from approval.unattended import forbidden_reason
from config.approval_mode import YES_ANSWER, ApprovalMode, affirmative_option
from utils.spans import span

if TYPE_CHECKING:
    from approval.approval_memory import ApprovalMemory
    from approval.models import Card
    from approval.unattended import UnattendedPolicy

logger = logging.getLogger(__name__)

# How many actions the memory decider may refuse in one run that is not a chat before
# the next one is put to the user. Claude Code's auto mode asks again after 3 blocks in a row.
DECIDER_REFUSAL_LIMIT = 3


class ActionKind(StrEnum):
    """What sort of thing a tool is about to do.

    The policy rules on facts, not on the agent's name: a hardcoded list of
    names only protects what somebody remembered to add to it, which is how
    every new agent started out unprotected.
    """

    SHELL_COMMAND = "shell_command"
    FILE_EDIT = "file_edit"
    GITHUB = "github"
    DEVICE = "device"
    BROWSER = "browser"
    MCP = "mcp"
    TOOL_CHANGE = "tool_change"
    OTHER = "other"


class Verdict(StrEnum):
    ALLOW = "allow"  # run it, no card
    ASK = "ask"  # surface a card and wait
    REFUSE = "refuse"  # never, whatever the mode


@dataclass(frozen=True)
class Action:
    """What a tool is about to do, described rather than judged.

    A tool fills in the facts that apply to it and leaves the rest. `summary`
    is for the human on the card; every other field is what the policy reads,
    so a decision is never taken by matching against formatted prose.
    """

    agent: str
    kind: ActionKind
    summary: str

    # Facts, filled in by whichever tool they belong to.
    command: str = ""
    operation: str = ""  # git/gh/device action name
    args: str = ""
    path: Path | None = None
    workspace: str = ""

    # The tool's own classification of itself.
    mutating: bool = True
    # The tool has *proved* this touches nothing - a read-only shell command, a
    # git status. Not a guess, and not "probably safe".
    read_only: bool = False
    # This action is work north filled in and is handing over for a decision
    # (an approval card with fields). Never auto-decided below autonomous: the
    # fields exist precisely because a human is meant to look at them.
    carries_work: bool = False
    # The tool recognises this as one of a few catastrophic shapes (`rm -rf /`,
    # a fork bomb, writing to a raw device). Refused outright below autonomous,
    # where the operator has made the mode the only authority.
    obviously_destructive: bool = False
    # Sends something to a person other than the operator, or spends money.
    # Never auto-approved below autonomous, whatever the rule table says: a sent
    # email cannot be unsent, and a payment cannot be taken back. The tool that
    # knows sets these; nothing guesses them from the action's text
    # (`forbidden_reason`).
    reaches_third_party: bool = False
    spends_money: bool = False
    # Reaches past the sandbox and the workspace: a push, a host the agent was not
    # given. In autonomous the memory decider approves these only when something
    # the user stated covers them - with nothing, a card waits (approval/decider.py).
    leaves_sandbox: bool = False
    # A file edit inside north's own scratch space (task handoff notes, personal
    # notes) rather than anywhere of the user's. See `tools._path.is_north_scratch`.
    in_north_scratch: bool = False
    # A file edit inside the throwaway copy a coding run was approved to work in. Nothing
    # real changes until a person lands the result, so the start card already covered it.
    isolated: bool = False
    # A shell command that already ran to a clean end in the contained box: writes only to its
    # task's own folders (the task folder and its notes) and temp, no caches, no network. What
    # it changed is north's own notes for this task, as a write_file there would be.
    ran_contained: bool = False
    # What a person would read to judge the action - a card's filled-in fields.
    # Shown to the memory decider; not part of the action's identity.
    details: str = ""
    # Where the action happens when that changes what it does: the folder a
    # command runs in, the repository a git command acts on. Part of the identity,
    # so a yes for one repository is not a yes for another.
    place: str = ""
    # A digest of what a write puts in place. Part of the identity, so a yes for
    # one content is not a yes for any content written to the same path later.
    content: str = ""
    # Changes north's own autonomy or settings. Never replayed, and below yolo
    # only a person decides it: a "yes" to yolo once must not raise it again.
    changes_north: bool = False
    # Every path the action names, resolved: a command's file arguments, the
    # folders it writes. What a "no" to it covers for the rest of the task. Not
    # part of the identity.
    paths: tuple[Path, ...] = ()
    # What a person's yes to this action also covers for the rest of the task, as the
    # tool words it: "read pages on linkedin.com in profile University". A later
    # action with the same scope in that task is not asked about again. Not part of
    # the identity; "" covers only the exact action.
    scope: str = ""
    # What a standing rule for this action names, as the tool words it: the kind of action and where,
    # "browser eval on linkedin.com in profile p1 (3f2a…)". Your answer to its card can become a rule
    # for all of north (approval.standing_rules). Not part of the identity; "" when no rule can stand for it.
    rule_scope: str = ""
    # The git repository a file edit by north's own tools lands in ("" for none).
    # Code changes there go to coding_agent, which works in an isolated copy and
    # runs the tests; north's own tools do not make them (CODING_STYLE §7).
    edits_repository: str = ""
    # When an earlier run of this task's flow already did this exact action that reaches someone
    # or spends money ("" for never). Set by the approval layer from its own record, so it is a
    # fact north established, shown on the card and to the memory decider. Not part of the identity.
    done_before: str = ""
    # For an action made of steps (a browser step list): the operation of each step that changes something.
    # The safe list allows the whole only when it allows every one of them. Not part of the identity.
    parts: tuple[str, ...] = ()
    # What kind of action this is, the same for every instance of it, as the tool words it: the tool and
    # operation, the control, and where ('browser click "Send invitation" on www.linkedin.com in profile
    # p1'); the person, the text and the count may differ. What a rule you make from an answer names
    # (approval.coverage). An old answer to the same kind decides nothing by itself. "" when the tool
    # cannot name it, or when the kind would be no wider than the action.
    kind_of: str = ""
    # The amount a payment is for, as `str(utils.money.Money)`, when the tool could read exactly one; else "".
    amount: str = ""

    def named_paths(self) -> tuple[Path, ...]:
        """What a "no" to this action covers: the paths it names, else the one it acts on."""
        if self.paths:
            return self.paths
        return (self.path,) if self.path else ()

    def describe(self) -> str:
        """A short, stable identity for this action, for learned decisions.

        Built from the facts rather than the rendered message, so "did you
        approve this before?" asks about the action itself and not about a
        sentence that happened to contain it. The facts are kept as they are:
        `Report.txt` is not `report.txt`, and `` `touch f` `` runs a command.
        """
        parts = [self.agent, self.kind.value]
        for name, value in (
            ("op", self.operation),
            ("cmd", self.command),
            ("args", self.args),
            ("path", str(self.path) if self.path else ""),
            ("in", self.place),
            ("content", self.content),
        ):
            if value:
                parts.append(f"{name}={value}")
        return " ".join(parts)


def standing_rule_key(rule_scope: str) -> str:
    """The key a standing rule is recorded and recalled under, beside your answers to single actions."""
    return f"standing rule: {rule_scope}"


# Kinds whose call you confirm even from your own panel: they run code, change north's tools, or reach GitHub.
_CONFIRMED_KINDS = frozenset({ActionKind.SHELL_COMMAND, ActionKind.TOOL_CHANGE, ActionKind.GITHUB})


def needs_your_confirmation(action: Action) -> bool:
    """Whether a call you start from a panel north made shows you its exact values before it runs.

    A panel's controls act as you, with no approval card (CODING_STYLE §7.3). But north wrote the panel, so
    a button can say one thing and do another: a send, a spend, a delete, a push, a command or a change to
    north is shown to you first. A light's switch or a slider is not.
    """
    return bool(
        action.reaches_third_party
        or action.spends_money
        or action.obviously_destructive
        or action.leaves_sandbox
        or action.changes_north
        or action.kind in _CONFIRMED_KINDS
    )


def needs_cover(action: Action) -> bool:
    """Whether a yes to *action* needs something you stated: it sends, spends, destroys or leaves the sandbox."""
    return bool(forbidden_reason(action) or action.obviously_destructive or action.leaves_sandbox)


def may_replay_yes(action: Action) -> bool:
    """Whether a yes to *action* may stand for the next identical one: never for a send, a spend or north's settings."""
    return not (action.changes_north or forbidden_reason(action))


@dataclass(frozen=True)
class Ruling:
    """A verdict plus the rule that produced it, and the memory it used, if any."""

    verdict: Verdict
    rule: str
    decided_by: str = ""
    memory_used: tuple[MemoryRef, ...] = ()
    # For a ruling that asks: what the card tells the user about why north asks, "" for nothing.
    note: str = ""

    @property
    def allowed(self) -> bool:
        return self.verdict is Verdict.ALLOW


@dataclass(frozen=True)
class Answer:
    """A card decided without the user: the decision, the option taken, and why.

    *values* answers a card's several questions, by field name.
    """

    decision: str
    chosen_option: str
    reason: str
    decided_by: str
    memory_used: tuple[MemoryRef, ...] = ()
    values: Mapping[str, str] = field(default_factory=dict)


class Decider(Protocol):
    """Decides for the user in Autonomous, from what north knows about them.

    Returns None when it cannot decide - an error, an unreadable reply, an
    abstention - and the card then waits for the user. See `approval/decider.py`.
    When no model could answer it raises that error instead: the request then
    waits for the model, not for the user (`approval/model_wait.py`).
    *session* is the run the request belongs to: whether it is a chat, and the user's messages.
    """

    async def rule(self, action: Action, session: Session = NO_SESSION) -> Answer | None: ...

    async def answer(self, card: Card, session: Session = NO_SESSION) -> Answer | None: ...

    async def guess(self, action: Action, session: Session = NO_SESSION) -> Answer | None: ...


@dataclass
class ApprovalPolicy:
    """Rules on an `Action`, and on who answers a question. The only code that reads the approval mode."""

    mode_provider: Callable[[], ApprovalMode] = lambda: ApprovalMode.ASK
    unattended: UnattendedPolicy | None = None
    approval_memory: ApprovalMemory | None = None
    decider: Decider | None = None
    # Finds the chat session of a task id. None: no run is a chat (tests, tools wired alone).
    sessions: SessionReader | None = None
    # The memory decider's refusals in each task, for DECIDER_REFUSAL_LIMIT. Kept in
    # memory: after a restart the count starts again, which only asks sooner.
    _refusals: Counter[str] = field(default_factory=Counter, repr=False)
    # Where a request waits when no model could answer for the memory decider.
    model_wait: ModelWait = field(default_factory=ModelWait)

    async def rule(self, action: Action, task_id: str | None = None) -> Ruling:
        """Decide whether *action* runs, asks, or is refused, once the mode's decider can answer.

        In Autonomous the memory decider needs a model. When none could answer, the action waits
        and is ruled on again: no model is a fault to correct, not a question for the user (issue
        #131). The mode is read again each time, so a change to Ask or Safe puts the card to them.
        """
        return await self.model_wait.until_answered(task_id, lambda: self._rule_now(action, task_id))

    async def _rule_now(self, action: Action, task_id: str | None) -> Ruling:
        """Decide whether *action* runs, asks, or is refused.

        The tiers are ordered from the least to the most judgement involved -
        a fact about the action first, the mode next, a deterministic allowlist
        after that, and only then anything learned. The first that matches wins,
        so a later, softer tier can never overturn an earlier, harder one.
        """
        mode = self.mode_provider()

        # 1. Reads nothing and changes nothing. True in every mode - this is what
        #    "ask" already means by "read-only actions run freely".
        if action.read_only or not action.mutating:
            return Ruling(Verdict.ALLOW, "read-only", DecidedBy.NORTH)

        # 1b. North writing its own notes. Asking about these would stall every
        #     unattended run that writes a handoff or a briefing, in every mode.
        if action.kind is ActionKind.FILE_EDIT and action.in_north_scratch:
            return Ruling(Verdict.ALLOW, "north's own scratch space", DecidedBy.NORTH)
        #     The same for a command proved to write nowhere else: it ran to a clean end in a box
        #     that let it write only to its task's folders and temp, with no network.
        if action.kind is ActionKind.SHELL_COMMAND and action.ran_contained and not action.leaves_sandbox:
            return Ruling(Verdict.ALLOW, "wrote only to its task's own folders, with no network", DecidedBy.NORTH)

        # 1c. An edit inside the isolated copy a coding run was approved to work in, in every mode.
        if action.kind is ActionKind.FILE_EDIT and action.isolated:
            return Ruling(Verdict.ALLOW, "an edit inside the run's isolated copy", DecidedBy.NORTH)

        # 1d. North's own tools do not edit inside a git repository, in any mode: that is
        #     coding_agent's work, in an isolated copy with the tests run (CODING_STYLE §7).
        if action.edits_repository:
            return Ruling(
                Verdict.REFUSE,
                f"this edits files in the git repository {action.edits_repository}; hand code changes "
                "there to coding_agent, which works in an isolated copy and runs the tests",
                DecidedBy.NORTH,
            )

        # 2. Modes that never ask. The operator has explicitly declined a
        #    hard-danger floor in both.
        if mode is ApprovalMode.YOLO:
            return Ruling(Verdict.ALLOW, "yes to everything", DecidedBy.YOLO)

        # 2b. North changing its own autonomy or settings: below yolo, a person
        #     decides, every time. Not the safe list, not a replay, not the model.
        if action.changes_north:
            return Ruling(Verdict.ASK, "a change to north's own settings")

        if mode is ApprovalMode.AUTONOMOUS:
            return await self._autonomous(action, task_id)

        # 3. A handful of catastrophic shapes are refused rather than asked
        #    about, below autonomous. Not a floor - autonomous passed above.
        if action.obviously_destructive:
            return Ruling(Verdict.REFUSE, "recognised as catastrophic", DecidedBy.NORTH)

        # 4. Work handed over for review is never auto-decided below autonomous.
        #    Checked before every learned tier: the fields are the thing a human
        #    is meant to read, so nothing may answer on their behalf.
        if action.carries_work:
            return Ruling(Verdict.ASK, "carries work for review")

        if mode is ApprovalMode.SAFE:
            # 4b. What you said never to do. Your other rules are for Autonomous: Safe asks about each send.
            if self.approval_memory is not None and (never := self.approval_memory.rules.forbids(action)) is not None:
                return Ruling(Verdict.REFUSE, never.why, DecidedBy.REPLAY)

            # 5. The deterministic safe subset: workspace-scoped edits, an
            #    allowlist of test/lint/build commands, local-only git. No model
            #    involved, which is why it can be trusted without a human.
            if (safe := self._safe_subset(action)) is not None:
                return safe

            # 6. The user's own prior decision for this exact action. Safe has
            #    no model tier: only deterministic facts and your own answers.
            if (recalled := self._recall(action)) is not None:
                return recalled

        return Ruling(Verdict.ASK, "not covered by any rule")

    async def answer(self, card: Card) -> Answer | None:
        """Answer a question card for the user, or None to ask, once the mode's decider can answer.

        A question waits for a model as an action does (`rule`).
        """
        return await self.model_wait.until_answered(card.task_id, lambda: self._answer_now(card))

    async def _answer_now(self, card: Card) -> Answer | None:
        """Answer a question card for the user, or None to ask.

        YOLO gives the yes answer. Autonomous lets the memory decider answer.
        Ask and Safe put every question to you: no model answers in your place.

        A question whose options include no yes gets "proceed with your best
        judgement", not its first option: asked "How would you like to proceed?"
        with "I'll delete it myself" first, YOLO picked that, and the reply told
        you that you had said you would delete it yourself.
        """
        if card.secret_names:
            # Only the user has their password: no mode can answer for them, not even yolo.
            return None
        mode = self.mode_provider()
        if mode is ApprovalMode.YOLO:
            if card.asks_several:
                values = {q.name: affirmative_option(q.options) or YES_ANSWER for q in card.fields}
                return Answer(ApprovalDecision.ANSWERED, "", "yes to everything", DecidedBy.YOLO, values=values)
            chosen = affirmative_option(card.options) or YES_ANSWER
            return Answer(ApprovalDecision.ANSWERED, chosen, "yes to everything", DecidedBy.YOLO)
        if mode is ApprovalMode.AUTONOMOUS and self.decider is not None:
            session = await self._session(card.task_id)
            if card.asks_several:
                return await self._answer_each(card, self.decider, session)
            with span("memory_decider"):
                return await self.decider.answer(card, session)
        return None

    @staticmethod
    async def _answer_each(card: Card, decider: Decider, session: Session) -> Answer | None:
        """The memory decider's answer to each of *card*'s questions, or None to ask if it cannot answer one."""
        answers: list[tuple[str, Answer]] = []
        for question in card.fields:
            asked = {"message": question.display_label(), "options": question.options, "fields": []}
            answer = await decider.answer(card.model_copy(update=asked), session)
            if answer is None:
                return None
            answers.append((question.name, answer))
        return Answer(
            ApprovalDecision.ANSWERED,
            "",
            "; ".join(answer.reason for _, answer in answers),
            DecidedBy.MEMORY_DECIDER,
            tuple(ref for _, answer in answers for ref in answer.memory_used),
            values={name: answer.chosen_option for name, answer in answers},
        )

    async def _autonomous(self, action: Action, task_id: str | None) -> Ruling:
        """Autonomous decides for you: the deterministic tiers first, then the memory decider.

        Your rules come first, limits included: what you ruled on is not judged again.
        An old answer to a similar action is not a rule. The decider reads it, with your
        reason, among everything else it knows.

        Prepared work skips the rules, the safe list and replays: its fields are what is
        being judged, and no tier here reads them. A decider that cannot decide
        leaves a card for the user, and so can a refusal (see `_refused`).
        """
        if not action.carries_work:
            if self.approval_memory is not None:
                ruled = self.approval_memory.rules.ruling(action, task_id)
                if ruled is not None:
                    return Ruling(Verdict.ALLOW if ruled.allowed else Verdict.REFUSE, ruled.why, DecidedBy.REPLAY)
            if (safe := self._safe_subset(action)) is not None:
                return safe
            if (recalled := self._recall(action)) is not None:
                return recalled
        if self.decider is None:
            return Ruling(Verdict.ASK, "the memory decider could not decide")
        session = await self._session(task_id)
        with span("memory_decider"):
            answer = await self.decider.rule(action, session)
        if answer is None:
            return Ruling(Verdict.ASK, "the memory decider could not decide")
        if answer.decision == ApprovalDecision.APPROVED:
            return Ruling(Verdict.ALLOW, answer.reason, DecidedBy.MEMORY_DECIDER, answer.memory_used)
        return self._refused(answer, session, task_id)

    async def guess(self, action: Action, task_id: str | None) -> str | None:
        """What north thinks you would answer to *action*, for the meter (approval.readiness); None: it does not know.

        Your answers to exact repeats and your rules are left out: they are yours, not a guess. It uses up
        no rule's limit and counts no refusal.
        """
        if not action.carries_work and (safe := self._safe_subset(action)) is not None:
            return ApprovalDecision.APPROVED if safe.allowed else ApprovalDecision.REJECTED
        if self.decider is None:
            return None
        answer = await self.decider.guess(action, await self._session(task_id))
        return answer.decision if answer is not None else None

    @property
    def is_learning(self) -> bool:
        """Whether you answer the cards yourself (Ask and Safe), so north can compare a guess with your answer."""
        return self.mode_provider() in (ApprovalMode.ASK, ApprovalMode.SAFE)

    def _refused(self, answer: Answer, session: Session, task_id: str | None) -> Ruling:
        """The memory decider said no: final in a run nobody watches, a card the user can overrule otherwise.

        In a chat the user is there, so the no is shown as a card with its reason and
        the user can still say yes: north refused a recording asked for in chat, and
        the user never saw the refusal (issue #82, item 1). In any other run, the
        refusals in one task after DECIDER_REFUSAL_LIMIT become cards too.
        """
        if task_id:
            self._refusals[task_id] += 1
        if session.from_chat:
            note = f"North would say no: {answer.reason}"
            return Ruling(Verdict.ASK, "you are in the chat, so north asks", note=note)
        if task_id and self._refusals[task_id] > DECIDER_REFUSAL_LIMIT:
            note = (
                f"North said no to {DECIDER_REFUSAL_LIMIT} actions in this task, so it asks about this one. "
                f"It would say no: {answer.reason}"
            )
            return Ruling(Verdict.ASK, "too many refusals in this task", note=note)
        return Ruling(Verdict.REFUSE, answer.reason, DecidedBy.MEMORY_DECIDER, answer.memory_used)

    async def _session(self, task_id: str | None) -> Session:
        """The chat session of *task_id*, or `NO_SESSION`; a lookup that fails is never a reason to stop."""
        if self.sessions is None or not task_id:
            return NO_SESSION
        try:
            return await self.sessions(task_id)
        except Exception:
            logger.warning("Could not read the session of task %s - deciding as for a run nobody watches", task_id)
            return NO_SESSION

    def _safe_subset(self, action: Action) -> Ruling | None:
        """The deterministic allowlist, or None when it does not apply.

        The hard rules are checked first, so no row in the rule table - and no
        entry someone adds on the web UI - can make a send or a spend
        auto-approvable. The table decides what is safe; it does not get to
        decide what is unsafe.
        """
        if self.unattended is None:
            return None
        if forbidden_reason(action):
            return None
        if (
            action.kind is ActionKind.SHELL_COMMAND
            # Writing outside the task's folder is yours to allow, whatever the command.
            and not action.leaves_sandbox
            and self.unattended.approves_command(action.command)
        ):
            return Ruling(Verdict.ALLOW, "test, lint or build command", DecidedBy.SAFE_LIST)
        if action.kind is ActionKind.DEVICE and self.unattended.approves_device(action.operation):
            return Ruling(Verdict.ALLOW, "reversible device toggle", DecidedBy.SAFE_LIST)
        if action.kind is ActionKind.BROWSER and self.unattended.approves_browser(action.operation):
            return Ruling(Verdict.ALLOW, "opening a page or filling a field, no click", DecidedBy.SAFE_LIST)
        # A step list is as safe as its steps: allowed when the list allows every step that changes something.
        if action.kind is ActionKind.BROWSER and self.unattended.approves_browser_steps(action.parts):
            return Ruling(Verdict.ALLOW, "steps that only open pages or fill fields", DecidedBy.SAFE_LIST)
        if self.unattended.approves_self_message(action.operation):
            return Ruling(Verdict.ALLOW, "message to you", DecidedBy.SAFE_LIST)
        if (
            action.kind is ActionKind.FILE_EDIT
            and action.path is not None
            and self.unattended.approves_edit(action.path, action.workspace or None)
        ):
            return Ruling(Verdict.ALLOW, "edit inside the task workspace", DecidedBy.SAFE_LIST)
        return None

    def _recall(self, action: Action) -> Ruling | None:
        """Replay the user's own prior decision for this exact action.

        A "no" always replays. A "yes" does not for a send, a spend or a change to
        north's own settings: those are asked about every time, and the safe list
        already refuses them, so a replay must not be the way round it.
        """
        if self.approval_memory is None:
            return None
        recalled = self.approval_memory.recall(action.agent, action.describe())
        why = "you approved this action before" if recalled == "approved" else "you rejected this action before"
        if recalled is None and action.rule_scope:
            # Your standing rule for this kind of action, made from an answer of yours (approval.standing_rules).
            recalled = self.approval_memory.recall(action.agent, standing_rule_key(action.rule_scope))
            verb = "allow" if recalled == "approved" else "refuse"
            why = f"your standing rule: {verb} {action.rule_scope}"
        if recalled == "approved" and not may_replay_yes(action):
            return None
        if recalled == "approved":
            return Ruling(Verdict.ALLOW, why, DecidedBy.REPLAY)
        if recalled == "rejected":
            return Ruling(Verdict.REFUSE, why, DecidedBy.REPLAY)
        return None
