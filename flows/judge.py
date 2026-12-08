"""Was a flow step's work done? A judge reads the step's result against its skill's success criteria.

A step ended "completed" when its model stopped, whatever it did: the daily LinkedIn outreach sent nothing
on 5 days in a row and each run read "completed" (2026-12-04 to 12-08). browser-use runs a judge after an
agent says it is done, and Anthropic's evaluation guide grades the outcome, not the agent's account of it.
The judge answers yes, no or unknown, from the step's own output and the tools it used; it never sees the
agent's reasoning. A "no" or "unknown" is shown to the user as needing attention (`FlowRunner._deliver`).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from inference.models import CompletionRequest
from utils.text import extract_json

logger = logging.getLogger(__name__)

COMPONENT = "flow_judge"
MET, NOT_MET, UNKNOWN = "yes", "no", "unknown"
_OUTPUT_CHARS = 6_000

_PROMPT = """You check whether one step of a scheduled task did its job. Judge only by the facts below.

Success criteria the step had to meet:
{criteria}

What the step returned (its own structured output):
{output}

Tools it used: {tools}

Did the step meet every criterion? Answer "yes" only when the output shows each one was met. Answer "no" when
the output shows one was not met, for example a count of 0 where work was expected, or a file that was not
made. Answer "unknown" when the output does not say either way.

JSON only: {{"met": "yes" | "no" | "unknown", "reason": "<one line: which criterion, and the fact that shows it>"}}"""


@dataclass(frozen=True)
class Judgement:
    """The judge's answer for one step."""

    met: str
    reason: str

    @property
    def needs_attention(self) -> bool:
        return self.met != MET

    def as_dict(self) -> dict[str, str]:
        return {"met": self.met, "reason": self.reason}


async def judge_step(router: Any, criteria: tuple[str, ...], output: dict[str, Any], tools: list[str]) -> Judgement:
    """The judge's answer for a step with *criteria* that returned *output*; "unknown" when it cannot answer."""
    prompt = _PROMPT.format(
        criteria="\n".join(f"- {item}" for item in criteria),
        output=json.dumps(output, default=str)[:_OUTPUT_CHARS],
        tools=", ".join(tools) or "none",
    )
    try:
        response = await router.complete(CompletionRequest(prompt=prompt, component=COMPONENT, json_mode=True))
        reply = extract_json(response.text)
    except Exception:
        logger.warning("Flow judge: the model call failed", exc_info=True)
        return Judgement(UNKNOWN, "north could not check the step: the judge's model did not answer")
    met = str((reply or {}).get("met") or "").strip().lower() if isinstance(reply, dict) else ""
    reason = str((reply or {}).get("reason") or "").strip() if isinstance(reply, dict) else ""
    if met not in (MET, NOT_MET, UNKNOWN):
        return Judgement(UNKNOWN, "the judge's answer could not be read")
    return Judgement(met, reason or "no reason given")
