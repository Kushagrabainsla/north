"""Safe sequential execution of skill-based declarative flows.

`FlowRunner` holds what is a flow's own: the order of the steps, their inputs,
each step's skill contract, the checks and the judge, test mode, and the
fingerprint a run was started under. It runs the steps and says how they
stopped (`ledger.RunOutcome`).

It owns no lifecycle. A run that is a task of its own is run by the one
lifecycle every run has (`Orchestrator.run_work`): the record's status, the
ledger rows, the wait for a model, pause, cancel, retries, the watchdog, the
restart rule, the cleanup and the learning are there, and exist once. A run
that is a step of another task (a test run an agent starts) only keeps its own
record; its task's lifecycle covers it.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import uuid
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

from agents.constants import NORTH_AGENT
from agents.models import AgentPayload
from approval import ApprovalDecision
from approval.continuation import CardOutcome
from approval.interaction import UserInteraction
from flows.models import flow_fingerprint
from flows.registry import FlowRegistry
from flows.store import STOPPED, WORKING, FlowRun, FlowRunStore, owns_its_task, task_of
from flows.validation import (
    schema_errors,
    step_tools,
    validate_flow_capabilities,
)
from inference.exceptions import missing_resource
from ledger import LedgerEntry, LedgerSource, LedgerStatus, RunOutcome
from skills.checks import run_checks
from tools.universal.flow_judge import judge_step
from utils.handoff import ensure_handoff_dir, missing_artifact_paths
from utils.time import format_local, localnow

logger = logging.getLogger(__name__)

# A run stopped at a step is ``paused`` (it needs you: an error to look at) or ``queued``
# (it needs a model or the network, and the one queue starts it again): `flows.store.STOPPED`.
__all__ = ["STOPPED", "FlowRunner"]
# A scheduled run that stops on an error leaves a card with these options. It
# waits, and the 09:00 reminder repeats it, until you choose one or handle the run
# on the Flows page. A one-off message saying "no rush" was all four failed
# nightly checks from Oct 19 to Oct 22 ever produced.
STOPPED_RUN_SOURCE = "flow-run-stopped"
RESUME_OPTION = "Resume"
DISCARD_OPTION = "Discard"
# Why a stopped run was ended without finishing: a newer scheduled run took its place, or you discarded it.
REPLACED_REASON = "Replaced by a newer run while it waited"
DISCARDED_REASON = "Discarded while paused"

# Not a lifecycle row: the task goes on, with the step's second run.
STEP_RERUN = "step_checks_failed"
_TRIGGER_WORDS = {"schedule": "scheduled flow run", "test": "test of a flow", "manual": "flow run"}
# What a run cut off by the caller's own stop is told; the lifecycle says the rest.
_CANCELLED_WHILE_RUNNING = "Cancelled while it ran."


def task_name(run: FlowRun) -> str:
    """How the Tasks page names a run: its flow, and what started it."""
    return f"{run.flow_name}: {_TRIGGER_WORDS.get(run.trigger, 'flow run')}"


def rerun_row(task: str, step: str, problems: list[str], agent_run_id: str) -> LedgerEntry:
    """The row that says *step*'s result failed its checks and the step runs once more.

    It carries the failed agent run's id, so the task page shows it at the end of that run.
    Without it the second run looked like the same work done twice.
    """
    checks = "check" if len(problems) == 1 else "checks"
    return LedgerEntry.new(
        source=LedgerSource.FLOW,
        task_id=task,
        run_id=agent_run_id or None,
        agent="flow",
        action=STEP_RERUN,
        status=LedgerStatus.FAILED,
        input=step,
        output="\n".join([f"{step} failed {len(problems)} {checks}, so it runs again:"] + [f"- {p}" for p in problems]),
    )


def step_approval_title(flow_name: str) -> str:
    """The title of the card that asks before a flow's step runs.

    Your decisions on these cards are remembered under it, so deleting the flow
    can find and forget them; the cards themselves are trimmed from history.
    """
    return f"Flow approval: {flow_name}"


def _waiting_note(exc: BaseException) -> str:
    resource = missing_resource(exc)
    return f"Waiting for {resource}: {exc}" if resource else ""


class FlowRunner:
    """Run each flow step as an agent executing one required skill.

    Flows coordinate procedures, not atomic operations. The selected agent gets
    the exact skill body as its execution contract and calls ordinary North tools
    through its existing tool loop. Those calls remain visible in the ledger and
    are guarded by the step's server-owned mutation policy.

    A step that errors pauses the run at that step, with the error and every
    earlier step's output (CODING_STYLE §13.5, #33). Running the same run id
    again resumes it there: finished steps are not repeated, and the approval
    layer refuses any action that already reached someone or spent money in
    this run. Only a decision of yours ends a run early (``rejected``).

    A step stopped by a missing resource - no model, no network - is not an
    error to look at: the run is ``queued``, and the queue every run waits in
    starts it again once the resource is back (#34).

    *lifecycle* is the one lifecycle (`Orchestrator`). Without it the runner
    only runs steps and records how they stopped, as it does for a run that is
    a step of another task.
    """

    def __init__(
        self,
        flow_registry: FlowRegistry,
        agent_registry,
        skill_registry,
        store: FlowRunStore,
        interaction: UserInteraction | None = None,
        *,
        tool_registry=None,
        workspace: str = "",
        stop_job: Callable[[str], Awaitable[None]] | None = None,
        judge_router=None,
        agent_runs=None,
        lifecycle=None,
    ) -> None:
        self._actions: dict[str, Callable[[dict[str, Any]], Awaitable[str]]] = {}
        # The one lifecycle every run has (`Orchestrator`): `run_work`, `cancel_task`, `pause_for_you`,
        # `run_agent_step`, `note`, `waiting_on_you`. Given after both exist (`use_lifecycle`).
        self._lifecycle = lifecycle
        # The record of each agent run and its events (`AgentRunStore`): it tells whether the
        # stopped attempts at a step made any tool call. None: north cannot tell, so it assumes they did.
        self._agent_runs = agent_runs
        # Checks a finished step against its skill's success criteria (`flow_judge`); None checks nothing.
        self._judge_router = judge_router
        # Stops the scheduled job that runs a flow, by its id: a run's task id is its job's id.
        self._stop_job = stop_job
        self._flows = flow_registry
        self._agents = agent_registry
        self._skills = skill_registry
        self._tools = tool_registry
        self._store = store
        self._interaction = interaction
        self._workspace = workspace
        self._resuming: set[str] = set()

    def use_lifecycle(self, lifecycle) -> None:
        """Run every run that is a task of its own under *lifecycle*, and tell it how such a run starts again."""
        self._lifecycle = lifecycle
        lifecycle.register_kind("flow", self.start_again)

    async def start_again(self, run_id: str) -> None:
        """Run a stopped or cut-off run again where it stopped: after a wait for a model, a pause, or a restart."""
        run = self._store.get(run_id)
        if run is None or run.status not in STOPPED | WORKING or run.run_id in self._resuming:
            return
        if run.status in WORKING and not self._is_a_task(run):
            # Something runs it now. Only the lifecycle knows of a run that reads "running" and is
            # not: one a restart cut off, which it starts again after checking that nothing runs it.
            return
        self._resuming.add(run.run_id)
        await self._resume(run)

    async def _rerun(self, run: FlowRun, step_name: str, problems: list[str], result) -> None:
        """Say that *step_name* runs once more because of *problems*. A failed record does not stop the run."""
        if self._lifecycle is None:
            return
        try:
            row = rerun_row(task_of(run), step_name, list(problems), str(getattr(result, "run_id", "") or ""))
            await self._lifecycle.note(row)
        except Exception:
            logger.warning("Could not record that step %r of %s runs again", step_name, run.flow_name, exc_info=True)

    async def _run_step(self, agent, payload: AgentPayload):
        """Run one step's agent: with the one retry rule when the lifecycle is here, else once."""
        if self._lifecycle is not None:
            return await self._lifecycle.run_agent_step(agent, payload)
        return await agent.run(payload)

    async def _continues(self, task_id: str, agent: str, prompt: str) -> bool:
        """Whether the agent run of a stopped step can go on from its checkpoint, given the same *prompt*."""
        if self._agent_runs is None or not hasattr(self._agent_runs, "continuable_run"):
            return False
        try:
            return await self._agent_runs.continuable_run(task_id, agent, prompt) is not None
        except (sqlite3.Error, ValueError):
            return False

    async def _earlier_tool_calls(self, run: FlowRun, step_name: str) -> int | None:
        """How many tool calls this run's earlier attempts at one step made; None if north cannot tell.

        Attempts are the agent runs of the run's task whose prompt is for this step and that
        started after the run did: two flow runs can share one task id.
        """
        if self._agent_runs is None:
            return None
        header = _step_header(run.flow_name, step_name)
        try:
            since = datetime.fromisoformat(run.created_at) if run.created_at else None
            attempts = await self._agent_runs.list_for_task(task_of(run))
            calls = 0
            for attempt in attempts:
                if not attempt.prompt.startswith(header) or (since and attempt.started_at < since):
                    continue
                events = await self._agent_runs.list_events(attempt.run_id)
                calls += sum(1 for event in events if event.get("event") == "tool_called")
        except (sqlite3.Error, ValueError):
            # Unknown is treated as "it did something": the step keeps the note, as before.
            logger.warning("Could not read the earlier attempts of step '%s'", step_name, exc_info=True)
            return None
        return calls

    def restart_decides(self, run: FlowRun) -> bool:
        """Whether the one lifecycle, not a job that came back, says if *run* goes on after a restart."""
        return self._is_a_task(run) and run.status in STOPPED | WORKING

    def run_of_firing(self, job_id: str) -> FlowRun | None:
        """The run a scheduled firing already began, if it began one."""
        return self._store.latest_for_task(job_id)

    async def replace_waiting(self, flow_name: str, *, keeping: str = "") -> list[FlowRun]:
        """End the runs of *flow_name* a newer scheduled run makes pointless; return them.

        A waiting run would do the newer run's work for a time that has passed:
        the Oct 23 briefings waited 23 hours for a model and arrived on Oct 24,
        and kept that day's from running at all. A scheduled run that paused is the
        same, and its card goes with it: from Nov 18 to Nov 21 each night's failed
        check left its own card, and five waited at once. The newer run leaves one
        card if it stops too, and says how many runs in a row stopped. A test run is
        evidence for activation, not the same work, so it stays, and so does a run
        being tried again right now, which is running, and the firing's own run (*keeping*).
        """
        return [
            await self.discard(run.run_id, reason=REPLACED_REASON)
            for run in self._store.list_runs(flow_name, limit=None)
            if run.run_id != keeping
            and not run.test_mode
            and run.run_id not in self._resuming
            and (run.status == "queued" or (run.status == "paused" and run.trigger == "schedule"))
        ]

    async def replace_asking(self, flow_name: str, *, keeping: str = "") -> list[FlowRun]:
        """End the scheduled runs of *flow_name* that wait on a card only you can answer; return them.

        Such a run reads "running": its step waits in the card, which never expires. `replace_waiting`
        left it, so each day's run asked the same question on a card of its own, and the cards piled
        up (issue #133). The newer run asks in its place, so one question waits. A run that works
        stays, and so do a test run, a run being tried again and the firing's own run (*keeping*).

        A run whose action waits for the approval model is the same (issue #131). Left alone, each
        day's run would wait, and all of them would act at one time when the model answered.

        The run is recorded first, so the stop does not record it again as cancelled by you. Its job
        is stopped next, and its cards are closed last: closed first, the step would wake and continue.
        """
        if self._stop_job is None or self._interaction is None:
            return []
        replaced: list[FlowRun] = []
        for run in self._store.list_runs(flow_name, limit=None):
            if (
                run.status not in WORKING
                or run.trigger != "schedule"
                or run.test_mode
                or run.run_id == keeping
                or run.run_id in self._resuming
                or not run.task_id
            ):
                continue
            # The run waits in the approval layer: for you on a card, or for the approval model.
            if self._interaction.blocked_on_you(run.task_id):
                waited_for = "your answer"
            elif run.task_id in self._interaction.tasks_waiting_for_model():
                waited_for = "the approval model"
            else:
                continue
            ended = await self._end(run, f"{REPLACED_REASON} for {waited_for}.")
            await self._stop_job(run.task_id)
            self._interaction.release(run.task_id)
            replaced.append(ended)
        return replaced

    def _stopped_in_a_row(self, run: FlowRun) -> list[FlowRun]:
        """The scheduled runs of *run*'s flow just before it that also stopped, newest first."""
        earlier: list[FlowRun] = []
        for other in self._store.list_runs(run.flow_name, limit=None):
            if other.run_id == run.run_id or other.test_mode or other.trigger != "schedule":
                continue
            ended_unfinished = other.status == "cancelled" and other.error.startswith(
                (REPLACED_REASON, DISCARDED_REASON)
            )
            if other.status not in STOPPED and not ended_unfinished:
                break
            earlier.append(other)
        return earlier

    def _repeat_note(self, run: FlowRun) -> str:
        """ "Stopped N scheduled runs in a row, since <day>." before the error, when this is not the first."""
        earlier = self._stopped_in_a_row(run)
        if not earlier:
            return ""
        since = format_local(datetime.fromisoformat(earlier[-1].created_at or earlier[-1].updated_at), "%b %d")
        return f"This flow stopped {len(earlier) + 1} scheduled runs in a row, since {since}.\n\n"

    async def discard_old_stopped(self, before: datetime) -> int:
        """End scheduled runs stopped since before *before*, and their cards; say so, and return how many.

        A stopped run is kept for you to resume, and nothing ever ended one you did not.
        """
        old = self._store.stopped_before(before)
        for run in old:
            await self.discard(run.run_id)
        if old and self._interaction is not None:
            names = ", ".join(sorted({run.flow_name for run in old}))
            await self._interaction.deliver(
                source="flow",
                title=f"Cleared {len(old)} old stopped run(s)",
                message=f"They had waited more than two weeks: {names}. Their finished steps stay on record.",
            )
        return len(old)

    async def _resume(self, run: FlowRun) -> None:
        try:
            await self.run(
                run.flow_name,
                run_id=run.run_id,
                task_id=run.task_id,
                test_mode=run.test_mode,
                trigger=run.trigger,
            )
        except Exception as exc:
            # The flow changed or was retired while the run waited: say so, and
            # leave it for you rather than retrying something that cannot run.
            current = self._store.get(run.run_id)
            if current is not None and current.status in STOPPED | WORKING:
                await self._pause(current, f"Could not resume: {exc}")
        finally:
            self._resuming.discard(run.run_id)

    def background(self, since: datetime, limit: int = 8) -> list[dict[str, Any]]:
        """What ran in the background since *since*, newest first: what north did while you were away.

        Every run but a test run, with its own status (a job's status went stale once its run was resumed)
        and the last file it saved that is still there. North's own flows show only when they did not
        finish or saved something: a finished cleanup every night is not news.
        """
        runs = []
        for run in self._store.list_runs(limit=200):
            if run.test_mode or datetime.fromisoformat(run.updated_at) < since:
                continue
            files = [path for path in produced_files(run) if Path(path).expanduser().is_file()]
            if self._is_norths_own(run.flow_name) and run.status == "completed" and not files:
                continue
            runs.append(
                {
                    "run_id": run.run_id,
                    "flow": run.flow_name,
                    "status": run.status,
                    "trigger": run.trigger,
                    "at": run.updated_at,
                    "error": run.error,
                    "file": str(Path(files[-1]).expanduser()) if files else "",
                }
            )
            if len(runs) == limit:
                break
        return runs

    async def ask_about_unasked_stops(self) -> int:
        """Leave the Resume/Discard card for each paused run that has none; return how many.

        A run a shutdown cut off was paused with no card, so the Flows page said it needed you and
        the attention panel, which shows only cards, had nothing (2026-11-18). Run at startup, after
        cut-off runs are paused: every paused run then has its card, whatever paused it. A waiting
        run resumes by itself and gets none.
        """
        if self._interaction is None:
            return 0
        asked = 0
        for run in self._store.list_runs(limit=None):
            if run.status != "paused" or run.test_mode or not run.task_id:
                continue
            if self._interaction.is_waiting(run.task_id, STOPPED_RUN_SOURCE):
                continue
            await self._deliver(run)
            asked += 1
        return asked

    async def decide_stopped_run(self, outcome: CardOutcome) -> None:
        """Carry out the option you chose on the card a stopped scheduled run left."""
        run = self._store.latest_for_task(outcome.card.task_id)
        if run is None or run.status not in STOPPED:
            return  # handled already, on the Flows page or by an earlier answer
        if outcome.chosen_option == RESUME_OPTION and run.run_id not in self._resuming:
            self._resuming.add(run.run_id)
            await self._resume(run)
        elif outcome.chosen_option == DISCARD_OPTION:
            await self.discard(run.run_id)

    def _is_a_task(self, run: FlowRun) -> bool:
        """Whether the one lifecycle runs *run*: it is here, and the run is a task of its own."""
        return self._lifecycle is not None and owns_its_task(run)

    async def _end(self, run: FlowRun, reason: str) -> FlowRun:
        """End *run* as cancelled, saying why. A task of its own ends through the lifecycle, with its cleanup."""
        if self._is_a_task(run) and await self._lifecycle.cancel_task(task_of(run), reason):
            return self._store.get(run.run_id) or run
        return self._store.update(
            run.run_id, status="cancelled", current_step=run.current_step, outputs=run.outputs, error=reason
        )

    async def _pause(self, run: FlowRun, reason: str) -> FlowRun:
        """Pause *run* for you, saying why."""
        if self._is_a_task(run) and await self._lifecycle.pause_for_you(task_of(run), reason):
            return self._store.get(run.run_id) or run
        return self._store.update(
            run.run_id, status="paused", current_step=run.current_step, outputs=run.outputs, error=reason
        )

    async def could_not_run(self, run_id: str, reason: str) -> None:
        """A run that was started hit an error outside its steps: it pauses where it is, saying why."""
        run = self._store.get(run_id)
        if run is not None and run.status in WORKING:
            await self._pause(run, reason)

    async def discard(self, run_id: str, *, reason: str = DISCARDED_REASON) -> FlowRun:
        """End a stopped run without finishing it, and close the card its stop left."""
        run = self._store.get(run_id)
        if run is None:
            raise KeyError(f"Unknown flow run: {run_id}")
        if run.status not in STOPPED:
            raise ValueError(f"Only a paused or waiting run can be discarded; this one is {run.status}.")
        run = await self._end(run, f"{reason}: {run.error}" if run.error else f"{reason}.")
        self._withdraw_stop_card(run.task_id)
        return run

    async def cancel_running(self, task_id: str) -> FlowRun | None:
        """Record the run started for *task_id* as cancelled, once it was stopped while it ran.

        Stopping a run's coroutine ends its step but writes nothing, so the run read
        "running" until the next start took it as cut off, ready to go on with work
        you had cancelled. A card the step waited on goes with the run: it stayed, and
        an answer to it did nothing.
        """
        run = self._store.latest_for_task(task_id)
        if run is None or run.status not in WORKING:
            return None
        if self._interaction is not None:
            self._interaction.release(task_id)
        return await self._end(run, _CANCELLED_WHILE_RUNNING)

    def _withdraw_stop_card(self, task_id: str) -> None:
        if task_id and self._interaction is not None:
            self._interaction.withdraw(task_id=task_id, source=STOPPED_RUN_SOURCE)

    def register_action(self, name: str, handler: Callable[[dict[str, Any]], Awaitable[str]]) -> None:
        """Make a maintenance job runnable as a built-in flow's step.

        The handler is deterministic server code that returns a one-line account
        of what it did. It gets the step's inputs, resolved the way a skill
        step's are (a reminder's text, for one). It is registered by whoever owns
        the state it touches, after that state exists, so the runner is built
        without it.
        """
        self._actions[name] = handler

    async def run(
        self,
        flow_name: str,
        *,
        run_id: str | None = None,
        task_id: str = "",
        agent: str = NORTH_AGENT,
        inputs: dict[str, Any] | None = None,
        test_mode: bool = False,
        trigger: str = "",
    ) -> FlowRun:
        # Running a stopped run again, by whatever path, answers the card its stop left.
        self._withdraw_stop_card(task_id)
        flow, run = self._open(
            flow_name,
            run_id=run_id,
            task_id=task_id,
            agent=agent,
            inputs=inputs,
            test_mode=test_mode,
            trigger=trigger,
        )
        if run.status in {"completed", "cancelled", "rejected"}:
            return run
        if self._is_a_task(run):
            # The one lifecycle runs it, and writes how it stopped. The steps only say how.
            await self._lifecycle.run_work(
                task_of(run),
                lambda: self._steps(flow, run, test_mode),
                name=task_name(run),
                details={"flow": run.flow_name, "run_id": run.run_id, "trigger": run.trigger},
                # North's own scheduled upkeep leaves no task rows unless it stops.
                quiet=run.trigger == "schedule" and self._is_norths_own(run.flow_name),
            )
        else:
            # A step of another task, whose lifecycle covers it: only this run's record is written.
            if run.status in STOPPED:
                self._store.update(run.run_id, status="running", current_step=run.current_step, outputs=run.outputs)
            outcome = await self._steps(flow, run, test_mode)
            position = self._store.get(run.run_id) or run
            self._store.update(
                run.run_id,
                status=outcome.status,
                current_step=position.current_step,
                outputs=position.outputs,
                error=outcome.reason,
            )
        run = self._store.get(run.run_id) or run
        if run.trigger == "schedule" and not run.test_mode:
            await self._deliver(run)
        return run

    async def _deliver(self, run: FlowRun) -> None:
        """Tell the user how a scheduled run ended: what it produced, or why it stopped.

        A schedule runs while nobody is watching, so its result has to be brought to the user. Scheduled
        briefings were written to a file every morning and never sent anywhere. A run that is waiting
        resumes by itself and says nothing yet.
        """
        if self._interaction is None or run.status not in _ENDED:
            return
        try:
            if run.status == "completed" and self._is_norths_own(run.flow_name):
                # north's housekeeping (cleanup, its self-check, the waiting-cards
                # reminder, which tells you itself) finishing is not news: "removed
                # 0 stale rows" every night would bury the reminders. Stopping is.
                return
            if run.status == "completed":
                # A step its judge did not find done: the run ended, but its work may not have happened.
                attention = f"{run.error}\n\n" if run.error else ""
                await self._interaction.deliver(
                    task_id=run.task_id or None,
                    source="flow",
                    title=f"{run.flow_name} needs attention" if run.error else f"{run.flow_name} is ready",
                    message=f"{attention}{_produced(run)}",
                )
            elif run.status in STOPPED:
                await self._interaction.report(
                    task_id=run.task_id or None,
                    agent="flow",
                    source=STOPPED_RUN_SOURCE,
                    title=f"{run.flow_name} stopped",
                    message=f"{self._repeat_note(run)}{run.error or 'It did not finish.'}\n\n"
                    f"{RESUME_OPTION} runs the step it stopped on again. {DISCARD_OPTION} ends the run.",
                    options=[RESUME_OPTION, DISCARD_OPTION],
                    rejecting=[DISCARD_OPTION],
                )
            else:
                await self._interaction.deliver(
                    task_id=run.task_id or None,
                    source="flow",
                    title=f"{run.flow_name} stopped",
                    message=run.error or "It did not finish.",
                )
        except Exception:
            logger.warning("Could not tell the user how scheduled flow %s ended", run.flow_name, exc_info=True)

    async def tell_could_not_start(self, flow_name: str, problem: str) -> None:
        """Say that a schedule fired and its flow could not begin. Once, while it lasts."""
        if self._interaction is not None:
            await self._interaction.deliver(
                source="flow", title=f"{flow_name} did not start", message=problem, key=_could_not_start(flow_name)
            )

    def started(self, flow_name: str) -> None:
        """The flow began: a notice that it could not is over."""
        if self._interaction is not None:
            self._interaction.clear_notice(_could_not_start(flow_name))

    def _is_norths_own(self, flow_name: str) -> bool:
        return self._flows.is_builtin(flow_name)

    def _open(
        self,
        flow_name: str,
        *,
        run_id: str | None = None,
        task_id: str = "",
        agent: str = NORTH_AGENT,
        inputs: dict[str, Any] | None = None,
        test_mode: bool = False,
        trigger: str = "",
    ) -> tuple[Any, FlowRun]:
        """Check that the flow can run, and write the run's record before any step starts, or find it."""
        flow = self._flows.get(flow_name)
        if flow.status != "active" and not (test_mode and flow.status == "candidate"):
            raise ValueError(f"Flow '{flow_name}' is {flow.status}, not active")

        report = validate_flow_capabilities(
            flow,
            skill_registry=self._skills,
            agent_registry=self._agents,
            tool_registry=self._tools,
            allow_candidate_skills=test_mode,
        )
        if not report.valid:
            raise ValueError("Flow is not executable: " + "; ".join(report.errors))

        fingerprint = flow_fingerprint(flow, self._skills.get)
        if (
            flow.status == "active"
            and not test_mode
            and flow.activation_fingerprint
            and flow.activation_fingerprint != fingerprint
        ):
            raise ValueError(
                f"Flow '{flow_name}' changed after activation because a referenced skill was edited; "
                "test and activate it again"
            )

        run_id = run_id or uuid.uuid4().hex
        run = self._store.get(run_id)
        if run is None:
            run = self._store.create(
                run_id=run_id,
                flow_name=flow.name,
                task_id=task_id,
                agent=agent,
                inputs=inputs,
                flow_fingerprint=fingerprint,
                test_mode=test_mode,
                trigger=trigger or ("test" if test_mode else "manual"),
            )
        elif run.flow_name != flow.name:
            raise ValueError(f"Run '{run_id}' belongs to flow '{run.flow_name}'")
        elif run.flow_fingerprint and run.flow_fingerprint != fingerprint:
            raise ValueError(f"Flow '{flow_name}' or one of its skills changed after run '{run_id}' started")
        elif run.test_mode != test_mode:
            raise ValueError(f"Run '{run_id}' cannot switch between test and execute mode")
        return flow, run

    def _stopped(self, run: FlowRun, index: int, outputs: list[dict[str, Any]], status: str, reason: str):
        """Record where the run stopped, and say how: the lifecycle writes the status."""
        self._store.checkpoint(run.run_id, current_step=index, outputs=outputs)
        return RunOutcome(status=status, reason=reason)

    def _stopped_by(self, run: FlowRun, index: int, outputs: list[dict[str, Any]], exc: Exception, said: str):
        """A step raised: a missing resource queues the run, anything else pauses it at the step."""
        self._store.checkpoint(run.run_id, current_step=index, outputs=outputs)
        resource = missing_resource(exc)
        if resource:
            return RunOutcome(status="queued", reason=_waiting_note(exc), waits_for=resource)
        return RunOutcome(status="paused", reason=said)

    async def _steps(self, flow, run: FlowRun, test_mode: bool) -> RunOutcome:
        """Run the flow's steps from where the run is, and say how they stopped. Writes position, never status."""
        outputs = list(run.outputs)
        # Only the step a paused or waiting run stopped on is told why it runs again, and only if its
        # earlier attempts made a tool call. Told "running again" after attempts that got no model and
        # did nothing, a model took the work as half done and stopped (Dec 8 outreach run).
        resume_at = run.current_step
        resumed_error = run.error if run.status in STOPPED else ""
        earlier_calls: int | None = None
        if resumed_error and resume_at < len(flow.steps):
            earlier_calls = await self._earlier_tool_calls(run, flow.steps[resume_at].name)
            if earlier_calls == 0:
                resumed_error = ""
        for index in range(run.current_step, len(flow.steps)):
            step = flow.steps[index]
            if step.action:
                handler = self._actions.get(step.action)
                if handler is None:
                    return self._stopped(
                        run,
                        index,
                        outputs,
                        "paused",
                        f"Step '{step.name}': system action '{step.action}' is not available.",
                    )
                try:
                    summary = await handler(_resolve_inputs(step.inputs, run.inputs, outputs))
                except Exception as exc:
                    return self._stopped_by(run, index, outputs, exc, f"Step '{step.name}' failed: {exc}")
                outputs.append(
                    {
                        "step": step.name,
                        "skill": "",
                        "agent": "system",
                        "data": {
                            "output": summary,
                            "summary": summary,
                            "result": {},
                            "tools_used": [],
                            "agent_run_id": "",
                            "artifacts": [],
                        },
                    }
                )
                self._store.checkpoint(run.run_id, current_step=index + 1, outputs=outputs)
                continue
            skill = self._skills.get(step.skill) if step.skill else None
            execution = skill.execution if skill else None
            # A run input with no value does not stop a step that a model runs (issue #130).
            # The input is left out, and the step's prompt tells the model which ones have no value.
            left_out: dict[str, str] = {}
            try:
                step_inputs = _resolve_inputs(step.inputs, run.inputs, outputs, left_out)
                not_given = {f"{place} is required" for place in left_out}
                input_errors = schema_errors(step_inputs, execution.inputs, path="inputs") if execution else []
                input_errors = [error for error in input_errors if error not in not_given]
                if input_errors:
                    raise ValueError("; ".join(input_errors))
                no_value = list(dict.fromkeys(left_out.values()))
                instructions = _fill_placeholders(step.instructions, run.inputs, outputs, no_value)
            except ValueError as exc:
                return self._stopped(
                    run,
                    index,
                    outputs,
                    "paused",
                    f"Step '{step.name}' needs valid inputs: {exc}",
                )
            # North runs every step. A skill's `execution.agent` is kept as written (it is part of
            # the fingerprint an active flow was tested under) but no longer chooses anything.
            selected_agent_name = NORTH_AGENT
            allowed_tools = step_tools(execution, step.inputs) if execution else ()
            # The step's own approval, never the skill's declared baseline
            # (execution.approval): a flow step must be able to require
            # different approval than the skill's default for this one use,
            # which is the entire reason FlowStep carries its own field.
            # Reading execution.approval here silently dropped every step's
            # override - a step declaring "before_step" ran with whatever the
            # skill's baseline happened to be instead.
            approval = step.approval
            success_criteria = (
                execution.success_criteria if execution else ("The step completed and returned useful evidence.",)
            )
            output_schema = execution.outputs if execution else {"type": "object", "properties": {}}

            if approval == "before_step":
                if self._interaction is None:
                    return self._stopped(
                        run,
                        index,
                        outputs,
                        "paused",
                        f"Approval required before step '{step.name}'.",
                    )
                # The run waits for you, and its card may not carry its task id: it is not stuck.
                waits = self._lifecycle.waiting_on_you(task_of(run)) if self._is_a_task(run) else nullcontext()
                with waits:
                    decision = await self._interaction.request_approval_status(
                        task_id=run.task_id or None,
                        agent=selected_agent_name,
                        title=step_approval_title(flow.name),
                        message=(
                            f"Step '{step.name}' is ready to run using {step.skill or 'inline instructions'} "
                            f"with executor '{selected_agent_name}'.\n\n{step.instructions}"
                        ),
                    )
                if decision is not ApprovalDecision.APPROVED:
                    return self._stopped(
                        run,
                        index,
                        outputs,
                        "rejected",
                        f"Approval was not granted for step '{step.name}'.",
                    )

            step_task_id = task_of(run)
            # A folder chosen for the flow, else the run's own (CODING_STYLE §16.1.1); never the
            # folder north was started in, where scheduled steps used to write.
            folder = self._workspace or ensure_handoff_dir(step_task_id)
            # The step, then once more if its result fails the skill's checks: told
            # exactly what failed, an agent fixes it; a second failure stops the run.
            failed_checks = ""

            prompt = partial(
                _step_prompt,
                flow.name,
                step,
                instructions,
                step_inputs,
                outputs,
                success_criteria,
                output_schema,
                earlier_calls=earlier_calls,
                no_value=no_value,
            )

            # The one resume rule (CODING_STYLE §15.5): a stopped step whose agent run kept a checkpoint
            # goes on from it. The agent matches a run to continue by its prompt, so the step gets the
            # prompt it had. With no checkpoint the step runs again, and is told why and what it did.
            step_note = resumed_error if index == resume_at else ""
            if step_note and await self._continues(
                step_task_id, selected_agent_name, prompt(resumed_error="", failed_checks="")
            ):
                step_note = ""
            for check_round in range(2):
                try:
                    selected_agent = self._agents.get(selected_agent_name)
                    result = await self._run_step(
                        selected_agent,
                        AgentPayload(
                            allow_candidate_skills=test_mode,
                            task_id=step_task_id,
                            prompt=prompt(
                                resumed_error="" if failed_checks else step_note, failed_checks=failed_checks
                            ),
                            workspace=folder,
                            # Chosen for the flow, or the run's own folder: the server grants it.
                            granted_workspace=folder,
                            skills=[step.skill] if step.skill else [],
                            allowed_tools=list(allowed_tools),
                            # "on_mutation" needs nothing here: every change a step
                            # makes already goes to the approval layer.
                            mutation_policy="deny" if approval == "never" else "allow",
                        ),
                    )
                except Exception as exc:
                    return self._stopped_by(run, index, outputs, exc, f"Skill step '{step.name}' failed: {exc}")

                if result.requires_approval or result.has_question:
                    return self._stopped(
                        run,
                        index,
                        outputs,
                        "paused",
                        result.question or f"Skill step '{step.name}' needs user attention.",
                    )
                # The agent's record says what was asked of it did not happen: a change was
                # refused or failed, or it hit a limit. Not a completed step, whatever it wrote.
                if (result.data or {}).get("outcome_status") == "blocked":
                    # Cut off at the step limit, its answer says what it finished and what is left.
                    cut_off = (result.data or {}).get("at_step_limit")
                    said = result.output if cut_off else result.summary or result.output
                    return self._stopped(
                        run,
                        index,
                        outputs,
                        "paused",
                        f"Step '{step.name}' could not finish: {said}"[:2_000],
                    )
                written: list[str] = []

                contract_output = _contract_output(result, output_schema)
                output_errors = schema_errors(contract_output, output_schema, path="output")
                if output_errors and check_round == 0:
                    # The work is often done and only the closing JSON is missing: the research briefing
                    # saved its file, ended in prose, and the run stopped (2026-11-18). One more try, told so.
                    failed_checks = "\n".join(
                        [f"- your final answer did not give the step's output: {error}" for error in output_errors]
                        + ["- if the work is done, do not redo it: end with only the JSON object the output names"]
                    )
                    await self._rerun(
                        run,
                        step.name,
                        [f"its final answer did not give the step's output: {error}" for error in output_errors],
                        result,
                    )
                    continue
                if output_errors:
                    return self._stopped(
                        run,
                        index,
                        outputs,
                        "paused",
                        _unreported(step.name, output_errors, folder),
                    )

                # A skill can promise files in its structured output. Verify that
                # they exist: prose and schema-valid paths are not evidence of saved work.
                artifact_schema = output_schema.get("properties", {}).get("artifacts", {})
                if artifact_schema.get("type") == "array" and artifact_schema.get("items", {}).get("type") == "string":
                    if "artifacts" not in contract_output and _final_json(result) is None:
                        return self._stopped(
                            run,
                            index,
                            outputs,
                            "paused",
                            f"Skill step '{step.name}' promises files, and its answer could not be read to see which.",
                        )
                    reported = contract_output.get("artifacts", [])
                    # A relative path is the step's folder's; the daemon's working directory never counts.
                    paths = [str(Path(folder) / path) for path in reported]
                    missing = missing_artifact_paths(paths)
                    if missing:
                        return self._stopped(
                            run,
                            index,
                            outputs,
                            "paused",
                            f"Skill step '{step.name}' reported missing or empty artifacts: " + ", ".join(missing),
                        )
                    written = list(dict.fromkeys([*written, *paths]))

                problems = (
                    await run_checks(execution.checks, contract_output, today=localnow().date()) if execution else []
                )
                if not problems:
                    break
                if check_round == 1:
                    return self._stopped(
                        run,
                        index,
                        outputs,
                        "paused",
                        f"Skill step '{step.name}' failed its checks: " + "; ".join(problems),
                    )
                failed_checks = "\n".join(f"- {problem}" for problem in problems)
                await self._rerun(run, step.name, problems, result)

            data = {
                "output": result.output,
                "summary": result.summary,
                "result": contract_output,
                "tools_used": result.tools_used,
                "agent_run_id": result.run_id,
                "artifacts": written,
            }
            if execution and self._judge_router is not None and not self._is_norths_own(flow.name):
                judged = await judge_step(
                    self._judge_router, tuple(execution.success_criteria), contract_output, list(result.tools_used)
                )
                data["judged"] = judged.as_dict()
            outputs.append(
                {
                    "step": step.name,
                    "skill": step.skill or "inline-instructions",
                    "agent": selected_agent_name,
                    "data": data,
                }
            )
            self._store.checkpoint(run.run_id, current_step=index + 1, outputs=outputs)

        self._store.checkpoint(run.run_id, current_step=len(flow.steps), outputs=outputs)
        return RunOutcome(status="completed", reason=_unmet(outputs))


def _unmet(outputs: list[dict[str, Any]]) -> str:
    """Why a finished run needs your attention: each step its judge did not find done; "" when none."""
    lines = []
    for item in outputs:
        judged = (item.get("data") or {}).get("judged") or {}
        if judged and judged.get("met") != "yes":
            verdict = "did not do its job" if judged.get("met") == "no" else "could not be checked"
            lines.append(f"Step '{item.get('step')}' {verdict}: {judged.get('reason')}")
    return "\n".join(lines)


_ENDED = frozenset({"completed", "failed", "paused", "rejected"})


def _could_not_start(flow_name: str) -> str:
    """The name of the problem "this flow's schedule fired and it could not begin"."""
    return f"flow-start:{flow_name}"


_MAX_DELIVERED_CHARS = 3_500  # a notice shows the start of a long file; the whole file is at the saved path


def produced_files(run: FlowRun) -> list[str]:
    """Every file *run*'s steps say they saved, in order: artifacts, a `file` result, or one named in the answer."""
    files: list[str] = []
    for item in run.outputs:
        data = item.get("data") or {}
        files.extend(str(path) for path in data.get("artifacts") or [])
        named = (data.get("result") or {}).get("file")
        if isinstance(named, str) and named:
            files.append(named)
        # A step whose answer is the JSON naming what it saved: delivered, the JSON itself reached the
        # dashboard as the news briefing's text, {"artifacts": ["/Users/…/2026-11-06.md"]}.
        files.extend(_artifacts_in(data.get("summary") or data.get("output")))
    return files


def _produced(run: FlowRun) -> str:
    """What a finished run made, for the user: the last file it wrote, else its last step's summary."""
    files = produced_files(run)
    for path in reversed(files):
        try:
            text = Path(path).expanduser().read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            continue
        if text:
            if len(text) > _MAX_DELIVERED_CHARS:
                text = text[:_MAX_DELIVERED_CHARS].rstrip() + "\n\n[cut short]"
            return f"{text}\n\n_Saved at {path}_"
    if files:  # named, but none could be read here: say where they are rather than nothing
        return f"Finished, and saved {Path(files[-1]).name}.\n\n_Saved at {files[-1]}_"
    last = (run.outputs[-1].get("data") or {}) if run.outputs else {}
    summary = str(last.get("summary") or last.get("output") or "").strip()
    if summary and summary not in ("{}", "[]"):
        return summary
    return "Finished. The Flows page shows what it did."


def _artifacts_in(answer: Any) -> list[str]:
    """The files a step's JSON answer says it saved: {"artifacts": [...]}; [] for any other answer."""
    if not isinstance(answer, str) or not answer.strip().startswith("{"):
        return []
    try:
        parsed = json.loads(answer)
    except ValueError:
        return []
    named = parsed.get("artifacts") if isinstance(parsed, dict) else None
    return [str(path) for path in named if isinstance(path, str) and path] if isinstance(named, list) else []


def _step_header(flow_name: str, step_name: str) -> str:
    """The start of every prompt for one flow step: the record of agent runs finds a step's attempts by it."""
    return f"Execute flow '{flow_name}', step '{step_name}'"


def _step_prompt(
    flow_name: str,
    step,
    instructions: str,
    inputs: dict[str, Any],
    outputs: list[dict[str, Any]],
    success_criteria: tuple[str, ...],
    output_schema: dict[str, Any],
    *,
    resumed_error: str = "",
    earlier_calls: int | None = None,
    failed_checks: str = "",
    no_value: list[str] | tuple[str, ...] = (),
) -> str:
    previous = {item["step"]: item.get("data", {}) for item in outputs}
    # The model decides what to do about an input with no value. North does not stop the run (issue #130).
    not_given = (
        f"No value was given for: {', '.join(no_value)}. These are not in the resolved inputs. "
        "For each one: if the skill or the step instructions state a default, use it. "
        "If not, ask with ask_user. Do not invent a value.\n\n"
        if no_value
        else ""
    )
    criteria = "\n".join(f"- {item}" for item in success_criteria)
    made = (
        f"Its earlier attempts made {earlier_calls} tool call{'' if earlier_calls == 1 else 's'}. "
        if earlier_calls
        else ""
    )
    resumed = (
        f"This step is running again after it stopped with: {resumed_error}\n"
        f"{made}Check what it already did before acting. Anything that reached someone else or spent money "
        "earlier in this run is refused if you try it again, so do not retry those.\n\n"
        if resumed_error
        else ""
    )
    checked = (
        f"Your last attempt at this step failed these checks:\n{failed_checks}\n"
        "Fix exactly these problems and keep what already passed. A file you saved is still "
        "there: correct it rather than starting over.\n\n"
        if failed_checks
        else ""
    )
    return (
        f"{_step_header(flow_name, step.name)}, using {step.skill or 'the inline procedure'}.\n\n"
        f"{resumed}{checked}"
        f"Step instructions:\n{instructions}\n\n"
        f"Resolved inputs:\n{json.dumps(inputs, indent=2, default=str)}\n\n"
        f"{not_given}"
        f"Previous step outputs:\n{json.dumps(previous, indent=2, default=str)}\n\n"
        f"Required success criteria:\n{criteria}\n\n"
        "Complete only this step. Your final response must be one JSON object matching this output schema:\n"
        f"{json.dumps(output_schema, indent=2, default=str)}\n\n"
        "Do not wrap the JSON in commentary. Include enough evidence in that object for the next step to use."
    )


def _final_json(result) -> dict[str, Any] | None:
    """The JSON object the agent ended with, or None when its final answer is not one."""
    text = str(result.output or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _unreported(step_name: str, errors: list[str], folder: str) -> str:
    """Why a step stopped when it twice did not report its result in the form the flow needs, in plain words.

    The card said "returned data outside skill 'research-paper-briefing's output contract: output.file is
    required", which tells you nothing, while the briefing was saved and only its closing line was missing.
    """
    return (
        f"Step '{step_name}' ran, but twice did not report its result in the form the flow needs "
        f"({'; '.join(errors)}). Its work may be saved already: look in {folder}. "
        "Resume runs the step again."
    )


def _contract_output(result, schema: dict[str, Any]) -> dict[str, Any]:
    """Normalize an agent result into the object validated and handed forward.

    The agent's final JSON comes first. `result.data` is the run's own bookkeeping, which
    passed any schema with no required field, and the answer was then never read at all.
    """
    data = result.data if isinstance(result.data, dict) else {}
    parsed = _final_json(result)
    if parsed and not schema_errors(parsed, schema, path="output"):
        return parsed
    if not schema_errors(data, schema, path="output"):
        return data
    return parsed if parsed is not None else data


_PLACEHOLDER = re.compile(r"\$\{(?:inputs|steps)\.[A-Za-z0-9_.-]+\}")


def _fill_placeholders(
    instructions: str, flow_inputs: dict[str, Any], outputs: list[dict[str, Any]], no_value: list[str]
) -> str:
    """*instructions* with each ``${inputs.x}`` / ``${steps.s.x}`` replaced by its value.

    The model never gets a placeholder as it is written. A step was handed a literal
    ``${inputs.journal_path}``, could do nothing with it, and the run was still
    recorded "completed" (issue #76, finding M15). A ``${inputs.x}`` with no value
    becomes plain words that say so, and its name goes in *no_value* for the step's
    prompt (issue #130). A ``${steps.s.x}`` with no value raises ValueError.
    """

    def value(match: re.Match[str]) -> str:
        left_out: dict[str, str] = {}
        resolved = _resolve_inputs({"_": match.group(0)}, flow_inputs, outputs, left_out)
        if left_out:
            (name,) = left_out.values()
            if name not in no_value:
                no_value.append(name)
            return f"[no value was given for '{name}']"
        return resolved["_"] if isinstance(resolved["_"], str) else json.dumps(resolved["_"], default=str)

    return _PLACEHOLDER.sub(value, instructions or "")


_LEFT_OUT = object()
_RUN_INPUT = "${inputs."


def _resolve_inputs(
    inputs: dict[str, Any],
    flow_inputs: dict[str, Any],
    outputs: list[dict[str, Any]],
    left_out: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve the small, explicit reference syntax supported by skill inputs.

    A reference with no value raises ValueError. With *left_out* given, a ``${inputs.x}``
    with no value does not: the input is left out of the result, and *left_out* gets its
    place in the step's inputs (``inputs.folder``) with the name of the run input (``x``).
    A step that a model runs uses this, because the model can use a default or ask
    (issue #130). A ``${steps.s.x}`` with no value always raises: an earlier step did
    not give its output.
    """
    values = {"inputs": flow_inputs, "steps": {item["step"]: item.get("data", {}) for item in outputs}}

    def resolve(value: Any, place: str) -> Any:
        if isinstance(value, str) and value.startswith("${") and value.endswith("}"):
            current: Any = values
            for part in value[2:-1].split("."):
                if not isinstance(current, dict) or part not in current:
                    if left_out is None or not value.startswith(_RUN_INPUT):
                        raise ValueError(f"Missing input reference {value}")
                    left_out[place] = value[len(_RUN_INPUT) : -1]
                    return _LEFT_OUT
                current = current[part]
            return current
        if isinstance(value, dict):
            items = {key: resolve(item, f"{place}.{key}") for key, item in value.items()}
            return {key: item for key, item in items.items() if item is not _LEFT_OUT}
        if isinstance(value, list):
            items = [resolve(item, f"{place}[{index}]") for index, item in enumerate(value)]
            return [item for item in items if item is not _LEFT_OUT]
        return value

    return resolve(inputs, "inputs")
