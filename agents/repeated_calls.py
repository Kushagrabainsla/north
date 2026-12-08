"""Stuck detection: the same call that keeps giving the same result.

A model that does not see that an action had no effect makes it again. In the 2026-12-08 LinkedIn run
one checkbox call was made about 60 times with the same result, and on 2026-12-03 a run repeated calls
148 times until it hit the iteration limit. Nothing in the loop counted them. OpenHands' StuckDetector
and browser-use's loop detection count repeats of an action with its observation; this does the same for
every tool.

A call counts as a repeat only when its tool, its params and its result are all the same as an earlier
call in the run: polling that sees a change, or a retry that gets a new error, is not a repeat. At
`NOTE_AT` repeats the result tells the model; at `STOP_AT` the run stops, blocked, and says why.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

NOTE_AT = 3
STOP_AT = 6
# Tools that ask the user or look for tools: the same call can rightly get the same answer again.
_NOT_COUNTED = frozenset({"request_approval", "ask_user", "request_secret", "find_tools"})


class RepeatedCalls:
    """How often each (tool, params, result) has come back in one run, and the first one that hit STOP_AT."""

    def __init__(self) -> None:
        self._counts: dict[str, int] = {}
        self.stuck = ""

    def count(self, tool_name: str, params: dict[str, Any], result: str) -> int:
        """Record one call and its result; how many times this exact pair has now come back (0: not counted)."""
        if tool_name in _NOT_COUNTED:
            return 0
        key = hashlib.sha256(
            json.dumps([tool_name, params, result], sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        self._counts[key] = times = self._counts.get(key, 0) + 1
        if times >= STOP_AT and not self.stuck:
            self.stuck = f"{tool_name} {_short(params)}"
        return times


def with_repeat_note(result: str, times: int, north_note: str) -> str:
    """*result* with north's note that this exact call gave this exact result *times* times."""
    note = (
        f"{north_note}This exact call has given this exact result {times} times in this task. Doing it again "
        f"will not change anything. Try a different way, or stop and report what blocks you. At {STOP_AT} "
        "times north stops the task."
    )
    try:
        parsed = json.loads(result)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        parsed["north_note"] = note
        return json.dumps(parsed)
    return f"{result}\n\n{note}"


def stopped_answer(stuck: str) -> str:
    """The run's answer when it stopped on a repeated call."""
    return (
        f"North stopped this task: the same call ({stuck}) gave the same result {STOP_AT} times, so repeating "
        "it was not making progress. Nothing after that call ran."
    )


def _short(params: dict[str, Any]) -> str:
    text = json.dumps({k: v for k, v in params.items() if v not in ("", [], {}, None, False)}, default=str)
    return text if len(text) <= 160 else text[:157] + "..."
