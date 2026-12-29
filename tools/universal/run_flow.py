"""RunFlowTool - start or resume a declarative flow."""

from __future__ import annotations

from typing import Any

from tools.base import Tool
from tools.models import ToolInput, ToolOutput
from tools.universal.flow_runner import FlowRunner

_NEEDS_YOU = frozenset({"failed", "needs_approval", "rejected", "paused"})
_SCHEDULED = "schedule"


class RunFlowTool(Tool):
    name = "run_flow"
    is_mutating = True
    starts_runs = True  # its runs' steps take the workspace lock; see `Tool.starts_runs`
    description = (
        "Start or resume a named skill-based flow. The flow runs sequentially and persists checkpoints; "
        "a step that errors pauses the run there, and passing its run_id resumes it at that step. "
        "Test mode is evidence collection, not a dry run: "
        "skills may execute real tools and keep the same approval boundaries, so use the smallest safe case."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Flow name."},
            "run_id": {"type": "string", "description": "Existing run ID to resume, if any."},
            "task_id": {"type": "string", "description": "Optional North task ID for approval events."},
            "inputs": {"type": "object", "description": "Initial values available as ${inputs.key}."},
            "mode": {
                "type": "string",
                "enum": ["execute", "test"],
                "description": "Use test to execute a candidate on the smallest safe case before activation.",
                "default": "execute",
            },
        },
        "required": ["name"],
    }

    def __init__(self, runner: FlowRunner) -> None:
        self._runner = runner

    async def run(self, input: ToolInput) -> ToolOutput:
        name = str(input.params.get("name") or "").strip()
        if not name:
            return ToolOutput(success=False, error="Parameter 'name' is required.")
        mode = str(input.params.get("mode") or "execute").strip().lower()
        if mode not in {"execute", "test"}:
            return ToolOutput(success=False, error="Parameter 'mode' must be execute or test.")
        return await self._start(
            name,
            run_id=str(input.params.get("run_id") or "").strip() or None,
            task_id=str(input.params.get("task_id") or "").strip(),
            inputs=input.params.get("inputs") if isinstance(input.params.get("inputs"), dict) else None,
            test_mode=mode == "test",
        )

    async def run_scheduled(self, name: str, job_id: str, inputs: dict[str, Any] | None = None) -> ToolOutput:
        """Run *name* because a schedule fired, with the schedule's *inputs* (a reminder's text).

        Separate from ``run`` so a run is recorded as scheduled only when the
        scheduler started it: the trigger is not a parameter an agent could
        set on itself.

        An earlier run of the flow still waiting on a missing resource is
        replaced by this one, which does the same work for now. Keeping it
        instead (#34) made a briefing that waited a day arrive a day late, and
        that day's never run. If the resource is still missing, this run waits
        in its place: one run per flow still waits.

        An earlier run that waits on a card only you can answer is replaced too.
        This run asks in its place, so one question waits, not one for each day
        (issue #133).

        The job's own run is another matter. A job comes back only after north
        was stopped, and its run is not started over: that repeated the finished
        steps. Under the one lifecycle the restart rule every run has decides
        whether it goes on by itself (`orchestrator/reconcile.py`).
        """
        own = self._runner.run_of_firing(job_id)
        if own is not None and (own.status == "completed" or self._runner.restart_decides(own)):
            # The job came back after north was stopped, and its run is on record. Whether a run
            # that was cut off goes on is the one restart rule's to say, not the job's: a run that
            # had begun to change something waits for you instead of running its step again.
            return ToolOutput(success=own.status not in _NEEDS_YOU, data=_view(own))
        await self._runner.replace_waiting(name, keeping=own.run_id if own else "")
        await self._runner.replace_asking(name, keeping=own.run_id if own else "")
        return await self._start(
            name, run_id=own.run_id if own else None, task_id=job_id, inputs=inputs, trigger=_SCHEDULED
        )

    async def _start(
        self,
        name: str,
        *,
        run_id: str | None = None,
        task_id: str = "",
        inputs: dict[str, Any] | None = None,
        test_mode: bool = False,
        trigger: str = "",
    ) -> ToolOutput:
        try:
            run = await self._runner.run(
                name,
                run_id=run_id,
                task_id=task_id,
                inputs=inputs,
                test_mode=test_mode,
                trigger=trigger,
            )
            if trigger == _SCHEDULED:
                self._runner.started(name)
            # A paused run stopped on something only you can resolve - an error
            # to look at, a card - so it is not a success. It waits, resumable.
            return ToolOutput(success=run.status not in _NEEDS_YOU, data=_view(run))
        except Exception as exc:
            if trigger == _SCHEDULED:  # nobody is watching a schedule, and no run row records this
                await self._runner.tell_could_not_start(name, str(exc))
            return ToolOutput(success=False, error=str(exc))

    def format_output(self, data: dict[str, Any]) -> str:
        return (
            f"Flow {data.get('run_id')} is {data.get('status')} "
            f"at step {data.get('current_step')}; {len(data.get('outputs') or [])} step(s) completed."
        )


def _view(run) -> dict[str, Any]:
    return {
        "run_id": run.run_id,
        "flow_name": run.flow_name,
        "status": run.status,
        "current_step": run.current_step,
        "outputs": run.outputs,
        "error": run.error,
        "test_mode": run.test_mode,
    }
