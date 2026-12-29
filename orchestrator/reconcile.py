"""The one restart rule: what happens to a run that was in flight when north stopped.

Every run in flight has a row in the run record (`RunningTaskStore`), whatever
its kind: a chat task, or a flow run that is a task of its own. A row still in
flight at startup is a run that was cut off, at any stage. The rule is one:

- A run that is paused or queued is left alone. You resume the first; the queue
  starts the second when a model is back.
- A run that had begun to change something is never run again by itself
  (unless ``resume_side_effecting``). Nor is one cut off for longer than the
  stuck threshold, or one that used up its resume attempts.
- Any other run goes on by itself, where it stopped.

What "never run again by itself" means is `Orchestrator.cannot_go_on`: a chat
task ends failed, and a flow run pauses at its step and asks you.

A flow run that is a step of another task is paused where it was; its task
follows the rule above. Never raises - recovery must not block startup.

See docs/CODING_STYLE.md Section 4.1 (single responsibility).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from ledger import CHAT
from orchestrator.constants import MAX_RESUME_ATTEMPTS

if TYPE_CHECKING:
    from orchestrator.orchestrator import Orchestrator

logger = logging.getLogger(__name__)


_CUT_OFF_STEP = "North stopped during this step. Resume to run it again."


def _why(task: Any, for_a_chat_task: str, for_a_step: str) -> str:
    """Why a run does not go on by itself, in the words of its kind: a chat task failed, a step waits for you."""
    return for_a_chat_task if task.kind == CHAT else for_a_step


async def pause_cut_off_steps(deps: Any) -> int:
    """Pause the runs that are a step of another task and were working when north stopped."""
    try:
        return await deps.running_task_store.pause_cut_off_steps(_CUT_OFF_STEP)
    except Exception:
        logger.exception("Could not pause the steps the last stop cut off")
        return 0


async def pause_cut_off_runs(deps: Any, orchestrator: Orchestrator) -> None:
    """With background work off (test mode) nothing is run again: a flow run that was cut off pauses.

    Chat tasks are left as they are, as before.
    """
    try:
        await pause_cut_off_steps(deps)
        for rt in await deps.running_task_store.list_all():
            if rt.kind != CHAT and rt.status in ("running", "retrying"):
                await orchestrator.cannot_go_on(rt, _CUT_OFF_STEP)
    except Exception:
        logger.exception("Could not pause the runs the last stop cut off")


async def recover_interrupted_tasks(
    deps: Any, orchestrator: Orchestrator, *, max_age_seconds: int, resume_side_effecting: bool = False
) -> None:
    """Apply the restart rule to every run that was in flight (see the module docstring).

    A run that already performed a side effect (a mutating tool succeeded) is not
    run again by itself unless *resume_side_effecting* is set, since re-running it could
    duplicate the action (a second git push, a second email).
    """
    try:
        store = deps.running_task_store
        await pause_cut_off_steps(deps)
        interrupted = await store.list_all()
        if not interrupted:
            logger.info("Recovery: no interrupted tasks found.")
            return

        now = datetime.now(UTC)
        resumed: list[str] = []
        queued: list[str] = []
        failed: list[str] = []
        for rt in interrupted:
            if rt.task_id in orchestrator.active_task_ids:
                continue  # already picked back up (shouldn't happen this early)
            # Paused tasks are user-initiated — only resume via explicit resume_paused_task().
            # Queued ones wait for a model: the queue runs them when one is back, and a
            # missing resource never uses up attempts (CODING_STYLE §13.5, #34). Taken
            # here, three outages, or a day of one, failed them at the next start.
            if rt.status in ("paused", "queued"):
                continue
            stalled_for = (now - rt.heartbeat_at).total_seconds()
            if rt.has_side_effects and not resume_side_effecting:
                await orchestrator.cannot_go_on(
                    rt,
                    _why(
                        rt,
                        "Interrupted after performing actions - not auto-resumed to avoid duplicating side "
                        "effects (e.g. a repeated push or message). Re-submit manually if you want it re-run.",
                        "North stopped during this step, after the step had begun to change something. It is "
                        "not run again by itself, so nothing is done twice. Resume to run it again.",
                    ),
                )
                failed.append(rt.task_id)
            elif rt.status == "retrying":
                # Cut off while the queue was running it again: it goes back to the queue, whose
                # attempts count no outage against it.
                await store.mark_queued(rt.task_id, attempt=rt.attempt)
                queued.append(rt.task_id)
            elif stalled_for > max_age_seconds:
                await orchestrator.cannot_go_on(
                    rt,
                    _why(
                        rt,
                        f"Interrupted task exceeded max age ({max_age_seconds}s) - marked failed.",
                        "North stopped during this step, too long ago to go on unasked. Resume to run it again.",
                    ),
                )
                failed.append(rt.task_id)
            elif rt.attempt >= MAX_RESUME_ATTEMPTS:
                await orchestrator.cannot_go_on(
                    rt,
                    _why(
                        rt,
                        f"Interrupted task exceeded {MAX_RESUME_ATTEMPTS} resume attempts - marked failed.",
                        f"North stopped during this step {MAX_RESUME_ATTEMPTS} times, so it is not run again "
                        "by itself. Resume to run it again.",
                    ),
                )
                failed.append(rt.task_id)
            elif await orchestrator.resume_interrupted(rt):
                resumed.append(rt.task_id)
            else:
                # North is at capacity: the queue starts it once a slot frees, rather than
                # its row reading "running" with nothing running it until the next start.
                await store.mark_queued(rt.task_id, attempt=rt.attempt)
                queued.append(rt.task_id)

        if resumed:
            logger.info("Recovery: resumed %d interrupted task(s): %s", len(resumed), resumed)
        if queued:
            logger.info("Recovery: left %d interrupted task(s) to the queue: %s", len(queued), queued)
        if failed:
            logger.warning("Recovery: %d task(s) do not go on by themselves: %s", len(failed), failed)
    except Exception:
        logger.exception("Startup recovery sweep failed")
