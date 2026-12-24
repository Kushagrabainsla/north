"""Auditing an agent's answer before it is accepted.

An agent narrates what it did - "created the file", "the tests pass". The model
has no way of knowing whether that is true; it writes what a successful answer
sounds like. Two checks stand between that narration and the recorded result:

1. **Claims vs evidence.** Completion claims in the answer are cross-checked
   against the tools that actually succeeded (`orchestrator/verification.py`).
2. **Self-repair.** Before anything is flagged, the agent gets one pass to
   either do the work or drop the claim.

Everything here is non-fatal and fails open: a violation annotates the answer
and is recorded, so a fabricated completion is visible rather than silent. The
opt-in critic pass at the end is the same shape - it flags a gap, never rewrites.
It judges the answer against what north did and what came back, not against the
answer's own words, and only where that matters: a run that tried to change
something, or one nobody was watching.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import Counter, deque
from typing import Any

from agents.base import Agent
from agents.models import AgentPayload, AgentResult
from agents.tool_output_reduction import salient_excerpt
from inference.cost_tracker import CostTracker
from inference.models import CompletionRequest
from orchestrator.journal import TaskJournal
from orchestrator.verification import evidence_sufficiency_violations, verify_claims
from utils.ids import generate_id
from utils.prompts import load_prompt
from utils.text import extract_json

logger = logging.getLogger(__name__)

# How much of the request and the answer the critic is shown. Enough to judge
# whether the answer addresses the request; short enough to stay a cheap call.
_CRITIC_REQUEST_CHARS = 4000
_CRITIC_ANSWER_CHARS = 8000
# What it is shown of the run: the last calls, each with the telling part of its result.
_CRITIC_ACTIONS = 30
_CRITIC_PARAMS_CHARS = 300
_CRITIC_RESULT_CHARS = 500
_UNTRUSTED_TAG = re.compile(r"</?\s*untrusted\s*>", re.IGNORECASE)

_SELF_REPAIR_INSTRUCTION = (
    "Do only what is still missing to close those gaps, with your tools, or rewrite your answer to "
    "remove any claim you did not verify with a tool. Never state something was done unless a tool did it. "
    "If a gap is not one, because the check misread the task, say why in one sentence at the end. "
    # A correction that answered only the check dropped the root cause and the fix it had explained.
    "Your reply replaces the previous answer, so give the whole answer again, with every part that is still true."
)


class ResultAuditor:
    """Checks an agent's answer against the evidence, repairing it where it can."""

    def __init__(
        self,
        *,
        journal: TaskJournal,
        self_repair: bool = True,
        critic: bool = False,
        tracked_router: CostTracker | None = None,
        tool_registry: Any = None,
    ) -> None:
        self._journal = journal
        self._self_repair = self_repair
        self._critic = critic
        self._tracked_router = tracked_router
        # Which tools north wrote: a device's state can be read only through one (CODING_STYLE §7.5).
        self._tool_registry = tool_registry

    def _tools_north_wrote(self) -> list[str]:
        registry = self._tool_registry
        return list(registry.names_written_by_north()) if registry is not None else []

    async def audit(
        self,
        task_id: str,
        agent: Agent,
        result: AgentResult,
        payload: AgentPayload | None = None,
        *,
        watched: bool = True,
    ) -> None:
        """Run every check over a finished agent result, annotating it in place.

        *watched* is whether a person started the run and can see it, not a schedule or a webhook.
        """
        await self.verify_claims(task_id, agent, result, payload)
        if not watched or _tried_change(result):
            await self.critique(task_id, agent, result, payload)

    # ------------------------------------------------------------------ #
    #  Claims vs evidence                                                  #
    # ------------------------------------------------------------------ #

    async def verify_claims(
        self, task_id: str, agent: Agent, result: AgentResult, payload: AgentPayload | None = None
    ) -> None:
        """Flag final-answer claims unsupported by tool evidence, repairing first."""
        # Only agentic agents report tool evidence (successful_tools is a list,
        # possibly empty); questions/approvals carry no completion claims.
        if result.successful_tools is None or result.requires_approval or result.has_question:
            return
        workspace = payload.workspace if payload is not None else None
        # verify_claims stats claimed paths on disk - off-thread so the check
        # never blocks the event loop (CODING_STYLE §10.3).
        violations = await asyncio.to_thread(
            verify_claims,
            result.output,
            result.successful_tools,
            workspace,
            evidence_actions=_evidence_actions(result),
            task=payload.prompt if payload is not None else "",
            tools_north_wrote=self._tools_north_wrote(),
        )
        if payload is not None:
            violations.extend(
                evidence_sufficiency_violations(
                    payload.prompt,
                    result.successful_tools,
                    _evidence_counts(result),
                    repository_context=bool(payload.workspace and agent.domain == "engineering"),
                )
            )
        if not violations:
            return

        # A correction is a new run with all its steps: after the step limit it would only pass the limit.
        if self._self_repair and payload is not None and not (result.data or {}).get("at_step_limit"):
            violations = await self._attempt_self_repair(task_id, agent, result, payload, violations)
            if not violations:
                return

        bullets = "\n".join(f"- {v}" for v in violations)
        await self._annotate(
            task_id,
            result,
            "\n\n---\n"
            "⚠️ **Unverified claims** - no tool evidence was found for part of this answer:\n"
            f"{bullets}\n\n"
            "Treat the above as not done until confirmed.",
        )
        await self._journal.record(
            task_id,
            "claims_unverified",
            agent=agent.name,
            output="; ".join(violations),
            error_type="unverified_claims",
            payload={"agent": agent.name, "violations": violations},
        )

    async def _attempt_self_repair(
        self, task_id: str, agent: Agent, result: AgentResult, payload: AgentPayload, violations: list[str]
    ) -> list[str]:
        """Give *agent* one pass to fix unsupported claims; return remaining violations.

        Adopts the corrected answer only if it has strictly fewer violations,
        folding its cost/tokens into *result*. On any failure the original answer
        and its violations are kept.
        """
        # The pass continues the finished run; it does not start the task again.
        # Given only the task and the gaps, an agent asked to re-activate a skill
        # validated it again and asked the user again to confirm what was done.
        done = ", ".join(sorted(_evidence_actions(result) or set(result.successful_tools or []))) or "nothing"
        feedback = (
            f"Your previous answer was:\n{result.output}\n\n"
            f"Already done in this task, by tools that succeeded: {done}. Do not repeat any of it.\n\n"
            "A verification check found gaps in that answer:\n"
            + "\n".join(f"- {v}" for v in violations)
            + f"\n\n{_SELF_REPAIR_INSTRUCTION}"
        )
        repair_payload = payload.model_copy(
            update={
                "run_id": generate_id(),
                "parent_run_id": result.run_id or payload.run_id,
                "attempt": payload.attempt + 1,
                "prompt": f"{payload.prompt}\n\n[correction required]\n{feedback}",
                # The correction notes above are north's, not the user's: a coding agent still gets only the request.
                "request": payload.request or payload.prompt,
                "allow_questions": False,
            }
        )
        await self._journal.emit(task_id, "self_repair_started", {"agent": agent.name, "violations": violations})
        try:
            repaired = await agent.run(repair_payload)
        except Exception:
            logger.warning("self-repair: agent %s failed during correction pass", agent.name, exc_info=True)
            return violations
        if repaired.successful_tools is None:
            return violations
        _carry_earlier_evidence(repaired, result)

        remaining = await asyncio.to_thread(
            verify_claims,
            repaired.output,
            repaired.successful_tools,
            payload.workspace,
            evidence_actions=_evidence_actions(repaired),
            task=payload.prompt,
            # As in the first check: without it, a light the pass did turn on was still "not done".
            tools_north_wrote=self._tools_north_wrote(),
        )
        remaining.extend(
            evidence_sufficiency_violations(
                payload.prompt,
                repaired.successful_tools,
                _evidence_counts(repaired),
                repository_context=bool(payload.workspace and agent.domain == "engineering"),
            )
        )
        if len(remaining) >= len(violations):
            return violations  # no improvement - keep the original answer

        _adopt_repaired_answer(result, repaired)
        await self._journal.record(
            task_id,
            "self_repair",
            agent=agent.name,
            output=f"corrected {len(violations) - len(remaining)} unverified claim(s)",
            event="self_repair_done",
            payload={"agent": agent.name, "remaining": remaining},
        )
        return remaining

    # ------------------------------------------------------------------ #
    #  The critic pass                                                     #
    # ------------------------------------------------------------------ #

    async def critique(self, task_id: str, agent: Agent, result: AgentResult, payload: AgentPayload | None) -> None:
        """Have a fast reviewer flag an answer that does not address the request, or that its run does not bear out.

        Opt-in (settings.critic_enabled). Non-blocking: on a clear gap it appends a
        short reviewer note and records a ``critic_flagged`` entry; it never rewrites
        or retries. Fails open - any error leaves the answer untouched.
        """
        if not self._critic or payload is None or self._tracked_router is None:
            return
        if result.requires_approval or result.has_question or not result.output.strip():
            return
        prompt = load_prompt("prompts/answer_critic.md").format(
            request=_clip(payload.request or payload.prompt, _CRITIC_REQUEST_CHARS),
            answer=_clip(result.output, _CRITIC_ANSWER_CHARS),
            actions=await _what_happened(agent, result, payload),
        )
        try:
            response = await self._tracked_router.complete(
                CompletionRequest(
                    prompt=prompt,
                    component="critic",
                    task_id=task_id,
                    json_mode=True,
                )
            )
            verdict = extract_json(response.text)
        except Exception:
            logger.debug("critic: review failed for agent %s", agent.name, exc_info=True)
            return

        if verdict.get("adequate", True):
            return
        gap = str(verdict.get("gap", "")).strip()
        if not gap:
            return
        await self._annotate(task_id, result, f"\n\n> ⚠️ **Reviewer note:** {gap}")
        await self._journal.record(
            task_id,
            "critic_flagged",
            agent=agent.name,
            output=gap,
            payload={"agent": agent.name, "gap": gap},
        )

    async def _annotate(self, task_id: str, result: AgentResult, note: str) -> None:
        """Attach a note to the answer and stream it, so a live reader sees it too."""
        result.output = f"{result.output}{note}"
        await self._journal.stream_note(task_id, note)


async def _what_happened(agent: Agent, result: AgentResult, payload: AgentPayload) -> str:
    """The calls behind *result* and what each returned, from the run's own record, for the critic.

    The correction pass is a run of its own, so its calls are read too.
    """
    store = getattr(getattr(agent, "deps", None), "agent_run_store", None)
    if store is None:
        return "(not recorded)"
    data = result.data if isinstance(result.data, dict) else {}
    run_ids = [result.run_id or payload.run_id, str(data.get("repair_run_id") or "")]
    try:
        events = [event for run_id in run_ids if run_id for event in await store.list_events(run_id)]
    except Exception:
        logger.warning("critic: could not read what run %s did", run_ids[0], exc_info=True)
        return "(not recorded)"
    lines = _action_lines(events)
    if not lines:
        return "(no tool was called)"
    left_out = len(lines) - _CRITIC_ACTIONS
    shown = lines[-_CRITIC_ACTIONS:]
    if left_out > 0:
        shown.insert(0, f"({left_out} earlier calls are not shown)")
    return "\n".join(shown)


def _action_lines(events: list[dict[str, Any]]) -> list[str]:
    """One line for each finished call: the tool, its params, whether it worked, and its result.

    Calls made together are announced together and answered in the same order, so a result
    belongs to the oldest open call of its tool.
    """
    open_calls: dict[str, deque[str]] = {}
    lines = []
    for event in events:
        data = event.get("data") or {}
        tool = str(data.get("tool") or "")
        if event.get("event") == "tool_called":
            params = json.dumps(data.get("params") or {}, default=str)
            open_calls.setdefault(tool, deque()).append(_clip(params, _CRITIC_PARAMS_CHARS))
        elif event.get("event") == "tool_result":
            waiting = open_calls.get(tool)
            params = waiting.popleft() if waiting else ""
            told = data.get("formatted") or data.get("error") or ""
            result = salient_excerpt(str(told), _CRITIC_RESULT_CHARS)
            verdict = "worked" if data.get("success") else "FAILED"
            lines.append(_UNTRUSTED_TAG.sub("", f"- {tool} {params} -> {verdict}: {result}"))
    return lines


def _tried_change(result: AgentResult) -> bool:
    return isinstance(result.data, dict) and bool(result.data.get("tried_change"))


def _clip(text: str, limit: int) -> str:
    """*text* within *limit*, saying so when it is cut: a cut answer is not one that stops early."""
    return text if len(text) <= limit else f"{text[:limit]} [... cut here for length]"


def _carry_earlier_evidence(repaired: AgentResult, earlier: AgentResult) -> None:
    """Count what the first run did as evidence for the correction too.

    The pass is told not to repeat that work, then was judged on its own tools alone,
    so an answer restating a commit the first run made was flagged and thrown away.
    """
    counts = Counter(_evidence_counts(earlier))
    counts.update(_evidence_counts(repaired))
    actions = Counter(_evidence_actions(earlier))
    actions.update(_evidence_actions(repaired))
    data = repaired.data if isinstance(repaired.data, dict) else {}
    repaired.data = {
        **data,
        "evidence_counts": dict(counts),
        "evidence_actions": dict(actions),
        "tried_change": _tried_change(earlier) or _tried_change(repaired),
        "repair_run_id": repaired.run_id or "",
    }
    repaired.successful_tools = list(
        dict.fromkeys([*(earlier.successful_tools or []), *(repaired.successful_tools or [])])
    )


def _adopt_repaired_answer(result: AgentResult, repaired: AgentResult) -> None:
    """Replace *result*'s answer with the corrected one, folding in its cost."""
    result.output = repaired.output
    result.summary = repaired.summary
    result.data = repaired.data
    result.successful_tools = repaired.successful_tools
    result.tools_used = repaired.tools_used
    result.cost_usd += repaired.cost_usd
    result.tokens_in += repaired.tokens_in
    result.tokens_out += repaired.tokens_out


def _evidence_counts(result: AgentResult) -> dict[str, int]:
    """Read per-tool success counts, tolerating results from older agents."""
    raw = result.data.get("evidence_counts") if isinstance(result.data, dict) else None
    if not isinstance(raw, dict):
        return dict.fromkeys(result.successful_tools or [], 1)
    return {str(name): max(0, int(count)) for name, count in raw.items() if isinstance(count, int | float)}


def _evidence_actions(result: AgentResult) -> dict[str, int]:
    """Read successful tool+action counts, tolerating results from older agents."""
    raw = result.data.get("evidence_actions") if isinstance(result.data, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {str(name): max(0, int(count)) for name, count in raw.items() if isinstance(count, int | float)}
