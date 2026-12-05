"""Episode consolidator: builds episodic memory from the ledger.

Single writer of task notes (episodic.db), through the memory gateway. Runs
when a task ends (memory/task_end_learning.py) and in north's hourly built-in
flow, reads the ledger for tasks that reached a terminal state since its
watermark, and records one episode per task with its outcome (success /
failed / cancelled). It has no timer of its own: a loop that
ran every 2 minutes was never started after the task-end path replaced it (#8).
Because episodes are a projection of the ledger, the store can be rebuilt by
replaying from an earlier watermark.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import os
import string
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from inference.base import InferenceRouter
from inference.exceptions import missing_resource
from inference.models import CompletionRequest
from ledger.base import LedgerFilters, LedgerWriter
from ledger.models import LedgerEntry, LedgerSource
from utils.prompts import load_prompt
from utils.repository import repository_identity
from utils.text import extract_json

if TYPE_CHECKING:
    from memory.base import MemoryGateway

logger = logging.getLogger(__name__)

_BATCH_SIZE = 200
_PER_TASK_ROW_LIMIT = 500
_WATERMARK_FILENAME = "episode_watermark.txt"

# Terminal task-level actions written by the Orchestrator, mapped to an outcome.
_TERMINAL_OUTCOME: dict[str, str] = {
    "task_completed": "success",
    # Not a success to learn from. A run that finished with failures was being
    # recorded as an exemplar, and the skill distiller learns from exemplars -
    # so a task that told the user "I could not complete the summary" was
    # distilled into a permanent skill whose first step was "read the handoff
    # file; if it is missing, stop". Later runs followed it and failed the same
    # way, which is a fixed prompt being overruled by a learned procedure.
    "task_completed_with_failures": "partial",
    "task_failed": "failed",
    "task_cancelled": "cancelled",
}
# The note's four lines. Asked for as a schema, so the router sends the task to the
# next model when a reply does not have them. As plain text, any reply was kept: a 7B
# model wrote 27 notes in its own form, some of them invented and two of them empty.
_NOTE_LINES = {"asked": "Asked", "did": "Did", "result": "Result", "next_time": "Next time"}
_NOTE_SCHEMA = {
    "type": "object",
    "properties": {name: {"type": "string"} for name in _NOTE_LINES},
    "required": list(_NOTE_LINES),
    "additionalProperties": False,
}
_APPROVAL_ACTION_PREFIX = "approval_responded:"

# Not lessons, so not episodes. An episode is recalled into later prompts as
# "relevant past context", three per run, and 32 of the 33 that were not
# successes taught nothing: 25 were test runs in throwaway temp folders
# (benchmarks, the live tests), 7 were "No model could serve planner" - the
# model rate-limited or an allowance spent, which says nothing about the task.
_TEMP_ROOTS = tuple(
    {str(Path(tempfile.gettempdir()).resolve()), "/tmp", "/private/tmp", "/var/folders", "/private/var/folders"}
)
# The failure types the orchestrator records when the model was not there (failure_handler.classify_error).
_NO_MODEL_ERRORS = frozenset({"model_unavailable", "rate_limit"})
# A task that called no tool and whose note says "Next time: nothing new" did
# nothing and taught nothing. On one install 33 notes said "nothing new", 8 of
# them greetings, and the memory-use judge found tasks used none of them. A
# task that called a tool is real work, so its note stays even when it says
# nothing new.
_NOTHING_NEW = "nothing new"
# The row the orchestrator writes when an agent run ends with its answer; it lists the tools the run called.
_AGENT_COMPLETED = "agent_completed"

# Ledger sources whose `input` is the user's original task prompt.
_PROMPT_SOURCES = frozenset(
    {LedgerSource.PROMPT, LedgerSource.MIC, LedgerSource.MANUAL_INJECTION, LedgerSource.WEBHOOK}
)


class EpisodeConsolidator:
    """Projects terminal ledger entries into episodic memory, one episode per task."""

    def __init__(
        self,
        ledger: LedgerWriter,
        memory: MemoryGateway,
        inference_router: InferenceRouter,
        north_home: Path,
    ) -> None:
        self._ledger = ledger
        self._memory = memory
        self._inference_router = inference_router
        self._watermark_path = north_home / _WATERMARK_FILENAME
        # Prevents a task-end run and the hourly flow from overlapping.
        self._lock = asyncio.Lock()

    async def run_once(self) -> int:
        """Process one batch and return the number of episodes recorded."""
        async with self._lock:
            return await self._process_batch()

    async def catch_up(self, max_batches: int = 50) -> int:
        """Process batches until the watermark stops moving; return the episodes recorded.

        Called when a task ends, so its note is written then, not at the next
        hourly run. One batch holds only 200 rows, and a long task writes more,
        so a single batch could stop short of the ending row that called it.
        """
        recorded = 0
        async with self._lock:
            for _ in range(max_batches):
                before = self._load_watermark()
                recorded += await self._process_batch()
                if self._load_watermark() == before:
                    break
        return recorded

    async def _process_batch(self) -> int:
        since = self._load_watermark()
        # Query oldest-first from the watermark so the watermark advances without skipping backlog entries.
        entries = await self._ledger.query(LedgerFilters(since=since, limit=_BATCH_SIZE, order_asc=True))
        recorded = 0
        for entry in entries:
            if entry.source == LedgerSource.SYSTEM and entry.action in _TERMINAL_OUTCOME and entry.task_id:
                try:
                    if await self._consolidate_task(entry.task_id, _TERMINAL_OUTCOME[entry.action]):
                        recorded += 1
                except Exception:
                    logger.exception(
                        "EpisodeConsolidator: failed on task %s - watermark not advanced, will retry",
                        entry.task_id,
                    )
                    break
            elif (
                entry.source == LedgerSource.APPROVAL
                and entry.action
                and entry.action.startswith(_APPROVAL_ACTION_PREFIX)
                and entry.task_id
                and self._is_learnable_approval(entry)
            ):
                # Prepared work can outlive its task. If its decision arrives
                # after the terminal episode was projected, rebuild that same
                # episode so the feedback remains part of task history.
                rows = await self._ledger.query(LedgerFilters(task_id=entry.task_id, limit=_PER_TASK_ROW_LIMIT))
                outcome = self._extract_terminal_outcome(rows)
                if outcome:
                    try:
                        if await self._consolidate_task(entry.task_id, outcome):
                            recorded += 1
                    except Exception:
                        logger.exception(
                            "EpisodeConsolidator: failed to add approval feedback for task %s",
                            entry.task_id,
                        )
                        break
            self._save_watermark(entry.timestamp)
        return recorded

    async def _consolidate_task(self, task_id: str, outcome: str) -> bool:
        """Build and upsert one episode for a terminal task. Returns True if recorded."""
        rows = await self._ledger.query(LedgerFilters(task_id=task_id, limit=_PER_TASK_ROW_LIMIT))
        if not rows:
            return False
        prompt = self._extract_prompt(rows)
        if not prompt:
            return False
        workspace = self._extract_workspace(rows)
        if _in_temp_folder(workspace) or (outcome != "success" and _ended_for_want_of_a_model(rows)):
            return False
        domain = self._extract_domain(rows)
        result = self._extract_result(rows, outcome)
        summary = await self._summarize(prompt, result, outcome)
        if _called_no_tool(rows) and _taught_nothing(summary):
            return False
        identity = repository_identity(workspace) if workspace else None
        await self._memory.record_note(
            task_id=task_id,
            domain=domain,
            summary=summary,
            outcome=outcome,
            project_id=identity.project_id if identity else "",
            workspace_id=identity.workspace_id if identity else "",
        )
        return True

    @staticmethod
    def _extract_prompt(rows: list[LedgerEntry]) -> str:
        """The originating user prompt: the oldest prompt-sourced entry's input."""
        for entry in reversed(rows):  # rows are newest-first; want the oldest
            text = (entry.input or "").strip()
            if entry.source in _PROMPT_SOURCES and text:
                return text
        return ""

    @staticmethod
    def _extract_domain(rows: list[LedgerEntry]) -> str:
        """The task's domain, stamped on the classification entry by the Orchestrator."""
        for entry in rows:
            if entry.action and entry.action.startswith("classified_as_") and entry.agent_output:
                domain = entry.agent_output.get("domain")
                if isinstance(domain, str) and domain:
                    return domain
        return "general"

    @staticmethod
    def _extract_workspace(rows: list[LedgerEntry]) -> str:
        """Read the workspace stamped on task submission/resumption metadata."""
        for entry in rows:
            if entry.action in {"task_received", "task_resumed"} and entry.agent_output:
                workspace = entry.agent_output.get("workspace")
                if isinstance(workspace, str) and workspace:
                    return workspace
        return ""

    @staticmethod
    def _extract_result(rows: list[LedgerEntry], outcome: str) -> str:
        if outcome == "cancelled":
            return "Task was cancelled before completion."
        # Agent outputs in chronological order (rows are newest-first).
        outputs = [(e.output or "").strip() for e in reversed(rows) if e.source == LedgerSource.AGENT and e.output]
        if outcome == "failed":
            terminal = next(
                (
                    e.output
                    for e in rows
                    if e.source == LedgerSource.SYSTEM and e.action in _TERMINAL_OUTCOME and e.output
                ),
                "",
            )
            outputs.append(f"Failure: {terminal}".strip() if terminal else "The task failed.")
        tools = _tools_used(rows)
        if tools:
            outputs.append("Tools used: " + ", ".join(tools))
        feedback = EpisodeConsolidator._extract_approval_feedback(rows)
        if feedback:
            outputs.append("Approval feedback:\n" + "\n".join(feedback))
        combined = "\n".join(o for o in outputs if o).strip()
        return combined or "No output was produced."

    @staticmethod
    def _extract_terminal_outcome(rows: list[LedgerEntry]) -> str | None:
        for entry in rows:
            if entry.source == LedgerSource.SYSTEM and entry.action in _TERMINAL_OUTCOME:
                return _TERMINAL_OUTCOME[entry.action]
        return None

    @staticmethod
    def _is_learnable_approval(entry: LedgerEntry) -> bool:
        data = entry.agent_output or {}
        return bool(data.get("source")) and data.get("decision") in {"approved", "rejected"}

    @staticmethod
    def _extract_approval_feedback(rows: list[LedgerEntry]) -> list[str]:
        feedback: list[str] = []
        for entry in reversed(rows):
            if (
                entry.source != LedgerSource.APPROVAL
                or not entry.action
                or not entry.action.startswith(_APPROVAL_ACTION_PREFIX)
            ):
                continue
            if not EpisodeConsolidator._is_learnable_approval(entry):
                continue
            data = entry.agent_output or {}
            decision = str(data["decision"])
            source = str(data["source"])
            reason = str(data.get("reason") or "No reason provided.")
            edited = data.get("edited_fields") or []
            edit_note = f" Edited fields: {', '.join(str(field) for field in edited)}." if edited else ""
            feedback.append(f"Source {source}: user {decision} the proposal. Reason: {reason}.{edit_note}")
        return feedback

    async def _summarize(self, prompt: str, result: str, outcome: str) -> str:
        """LLM summary for retrieval, with a plain truncated fallback (tests/offline)."""
        fallback = f"Task: {prompt[:200]}\nResult: {result[:500]}"
        try:
            response = await self._inference_router.complete(
                CompletionRequest(
                    prompt=load_prompt("prompts/episode_summary.md").format(
                        prompt=prompt, result=result[:3000], outcome=outcome
                    ),
                    component="episode_consolidator",
                    task_id=None,  # task already finished; no live cost to attribute
                    response_schema=_NOTE_SCHEMA,
                )
            )
            note = extract_json(response.text)
            return "\n".join(f"{label}: {str(note[name]).strip()}" for name, label in _NOTE_LINES.items())
        except Exception as exc:
            # With the model away, try again later: the raw fallback cut a task
            # and its error off mid-sentence and was recalled like a lesson.
            if missing_resource(exc):
                raise
            logger.warning("EpisodeConsolidator: summarization failed, using fallback", exc_info=True)
            return fallback

    def _load_watermark(self) -> datetime.datetime | None:
        try:
            text = self._watermark_path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None
        try:
            return datetime.datetime.fromisoformat(text) if text else None
        except ValueError:
            return None

    def _save_watermark(self, timestamp: datetime.datetime) -> None:
        try:
            advanced = timestamp + datetime.timedelta(microseconds=1)
            self._watermark_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._watermark_path.with_suffix(".tmp")
            tmp.write_text(advanced.isoformat(), encoding="utf-8")
            os.replace(tmp, self._watermark_path)
        except OSError:
            logger.warning("EpisodeConsolidator: failed to persist watermark", exc_info=True)


def _in_temp_folder(workspace: str) -> bool:
    """A run in a throwaway temp folder is a test: a benchmark or a live test, not the user's work."""
    if not workspace:
        return False
    resolved = str(Path(workspace).resolve())
    return any(resolved == root or resolved.startswith(root.rstrip("/") + "/") for root in _TEMP_ROOTS)


def _ended_for_want_of_a_model(rows: list[LedgerEntry]) -> bool:
    """The task stopped because no model could answer, so it says nothing about the task."""
    return any(entry.error_type in _NO_MODEL_ERRORS for entry in rows)


def _tools_used(rows: list[LedgerEntry]) -> list[str]:
    """Every tool the task called, first call first.

    The agent lists each tool it called (failed calls too) on its agent_completed
    row; the ledger has no row per call.
    """
    return list(dict.fromkeys(tool for entry in reversed(rows) for tool in entry.tools_used or []))


def _called_no_tool(rows: list[LedgerEntry]) -> bool:
    """The ledger shows that the task called no tool.

    Only an agent_completed row lists tools, so a run that never wrote one
    (cancelled, failed, stopped) may have called many: on one install a
    cancelled Kasa task had 77 rows, approvals among them, and no tools listed.
    So each run of the task must have ended with its agent_completed row.
    """
    finished = {e.run_id for e in rows if e.source == LedgerSource.AGENT and e.action == _AGENT_COMPLETED}
    started = {e.run_id for e in rows if e.run_id}
    return bool(finished) and started <= finished and not _tools_used(rows)


def _taught_nothing(summary: str) -> bool:
    """The note's "Next time" line is "nothing new": the model found no lesson in the task."""
    _, found, next_time = summary.rpartition(f"\n{_NOTE_LINES['next_time']}:")
    return bool(found) and next_time.strip(string.whitespace + string.punctuation).casefold() == _NOTHING_NEW
