"""What each of the agent's model calls decided, for the task page's timeline.

A model-call row in the ledger holds the model, the tokens and the time, and no
more: the timeline showed 25 rows of "Model call: the agent's next step" and no
way to see what any of them did. What a call decided is in the agent run's own
events (``agent_run_events``): the ``inference_call`` of the agent's turn, then
the ``tool_called`` events of the tools it asked for, then their results. A turn
that asked for no tool gave the run's answer.

``decisions`` joins the two: for each model-call row of the agent's own turns, the
tools it called (each with what it acted on, its input and the start of its
result) or the answer. A row is matched to its turn by its tokens and duration,
which are the same numbers written to both places. Events are pruned after some
days; a row with no events left is shown as before.

Each tool call has a title: the ``purpose`` the model gave with it ("Read the last
14 days of briefings"), or else fixed wording for its tool ("Ran a command").
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from utils.secrets import redact

# The component of the agent loop's own calls. Its other calls ("north:compact") are not turns.
AGENT_TURN = "north"
# The input that says what a call acted on, in the order looked for.
ACTION_INPUTS = ("path", "url", "command", "query", "what", "fact", "action", "mode")
_TARGET_CHARS = 160
_VALUE_CHARS = 300
_INPUT_CHARS = 1_500
_RESULT_CHARS = 400
_ANSWER_CHARS = 300
_HOME = str(Path.home())
# What every event carries, which says nothing about a result.
_BOOKKEEPING = frozenset({"tool", "success", "chars", "task_id", "event", "timestamp", "run_id", "attempt"})


def action_target(params: Mapping[str, Any]) -> str:
    """What a tool call acted on: its path, address, command or query. A URL keeps its query parameters.

    The home folder reads ``~``: every path north writes starts with it.
    """
    key = next((key for key in ACTION_INPUTS if params.get(key)), "")
    if not key:
        return ""
    target = str(params[key])
    query = params.get("params")
    if key == "url" and isinstance(query, Mapping) and query:
        target += "?" + "&".join(f"{name}={value}" for name, value in query.items())
    target = redact(target.replace(_HOME, "~"))
    return target if len(target) <= _TARGET_CHARS else target[:_TARGET_CHARS] + "…"


# A call's title when the model gave no purpose: what the tool does, with the one input that names
# its object. Old runs and models that skip the optional field (small local ones) get these.
_WORDING: dict[str, tuple[str, str]] = {
    "browser": ("Used the browser", ""),
    "web_search": ("Searched the web", "query"),
    "list_dir": ("Listed", "file"),
    "bash": ("Ran a command", ""),
    "fetch_url": ("Fetched", "host"),
    "read_file": ("Read", "file"),
    "write_file": ("Wrote", "file"),
    "patch_file": ("Changed", "file"),
    "search_files": ("Searched files", "query"),
    "update_plan": ("Updated the plan", ""),
    "find_tools": ("Looked for tools", ""),
    "use_skill": ("Opened a skill", ""),
    "git": ("Ran git", ""),
    "lint": ("Checked the code style", ""),
    "check_types": ("Checked the types", ""),
    "ask_user": ("Asked you a question", ""),
    "request_approval": ("Asked for your approval", ""),
    "request_secret": ("Asked you for a secret", ""),
    "read_tool_output": ("Read the rest of a tool result", ""),
    "delegate_task": ("Gave part of the task to another agent", ""),
    "run_flow": ("Ran a flow", ""),
}


def fixed_wording(tool: str, params: Mapping[str, Any]) -> str:
    """A call's title in fixed words: "Fetched export.arxiv.org", "Wrote 2026-12-08.md", "Ran a command"."""
    verb, part = _WORDING.get(tool, (f"Used {tool}", ""))
    if part == "host":
        host = urlsplit(str(params.get("url") or "")).hostname or ""
        return f"{verb} {host}" if host else verb
    if part == "file":
        name = Path(str(params.get("path") or "")).name
        return f"{verb} {name}" if name else verb
    if part == "query" and params.get("query"):
        return f'{verb} for "{redact(str(params["query"]))[:80]}"'
    return verb


def _short(value: Any) -> Any:
    """*value* with every long string cut, for showing a tool's input."""
    if isinstance(value, str):
        return value if len(value) <= _VALUE_CHARS else value[:_VALUE_CHARS] + "…"
    if isinstance(value, Mapping):
        return {key: _short(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_short(item) for item in value]
    return value


def _input_text(params: Mapping[str, Any]) -> str:
    text = redact(json.dumps(_short(dict(params)), indent=2, ensure_ascii=False, default=str).replace(_HOME, "~"))
    return text if len(text) <= _INPUT_CHARS else text[:_INPUT_CHARS] + "…"


def _result_text(result: Mapping[str, Any]) -> str:
    """The start of a tool's result: its text, its error, or else its own fields (``find_tools`` gives a list)."""
    text = str(result.get("formatted") or result.get("error") or "").strip()
    if not text:
        fields = {key: value for key, value in result.items() if key not in _BOOKKEEPING}
        text = json.dumps(_short(fields), ensure_ascii=False, default=str) if fields else ""
    text = redact(text.replace(_HOME, "~"))
    return text if len(text) <= _RESULT_CHARS else text[:_RESULT_CHARS] + "…"


def _when(event: Mapping[str, Any]) -> str:
    """When an event was emitted. Rows are stored out of order now and then, so their ids do not tell."""
    return str((event.get("data") or {}).get("timestamp") or event.get("timestamp") or "")


def _key(values: Mapping[str, Any]) -> tuple[int, int, int]:
    return (int(values.get("tokens_in") or 0), int(values.get("tokens_out") or 0), int(values.get("duration_ms") or 0))


def _turns(events: Iterable[Mapping[str, Any]], answer: str) -> list[dict[str, Any]]:
    """The agent's turns in one run, in order: each one's key, the tools it called, or the run's answer."""
    turns: list[dict[str, Any]] = []
    results: list[list[Mapping[str, Any]]] = []
    for event in sorted(events, key=_when):
        data = event.get("data") or {}
        kind = event.get("event")
        if kind == "inference_call" and data.get("component") == AGENT_TURN:
            turns.append({"key": _key(data), "steps": []})
            results.append([])
        elif kind == "tool_called" and turns and data.get("tool"):
            params = data.get("params") if isinstance(data.get("params"), Mapping) else {}
            tool = str(data["tool"])
            turns[-1]["steps"].append(
                {
                    "tool": tool,
                    "title": redact(str(data.get("purpose") or "")) or fixed_wording(tool, params),
                    "target": action_target(params),
                    "input": _input_text(params),
                }
            )
        elif kind == "tool_result" and turns and data.get("tool"):
            results[-1].append(data)
    for turn, found in zip(turns, results, strict=True):
        for step in turn["steps"]:
            # A result goes to the first call of its tool that has none: parallel calls finish in any order.
            result = next((item for item in found if item.get("tool") == step["tool"]), None)
            if result is not None:
                found.remove(result)
                step["ok"] = bool(result.get("success"))
                step["result"] = _result_text(result)
    if turns and not turns[-1]["steps"] and answer:
        turns[-1]["answer"] = redact(answer[:_ANSWER_CHARS].replace(_HOME, "~"))
    return turns


def decisions(
    entries: Iterable[Any],
    events_by_run: Mapping[str, list[dict[str, Any]]],
    answers: Mapping[str, str],
) -> dict[str, dict[str, Any]]:
    """For each model-call row of an agent turn, by row id: ``{"steps": [...]}`` or ``{"answer": ...}``."""
    turns = {run_id: _turns(events, answers.get(run_id, "")) for run_id, events in events_by_run.items()}
    decided: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if getattr(entry, "action", "") != "inference_call" or getattr(entry, "output", "") != AGENT_TURN:
            continue
        waiting = turns.get(str(getattr(entry, "run_id", "") or ""), [])
        key = _key({name: getattr(entry, name, 0) for name in ("tokens_in", "tokens_out", "duration_ms")})
        turn = next((item for item in waiting if item["key"] == key), None)
        if turn is None:
            continue
        waiting.remove(turn)
        if turn["steps"]:
            decided[entry.id] = {"steps": turn["steps"]}
        elif turn.get("answer"):
            decided[entry.id] = {"answer": turn["answer"]}
    return decided
