"""Every tool call may say what it does, in a few words, for the task page's timeline.

A model call's row said "the agent's next step" and nothing more. The model now
gets one optional ``purpose`` input on every tool. North takes it out before the
tool runs, and keeps it in the history so the model goes on writing it.
"""

from __future__ import annotations

import json

from agents.agentic_llm_agent import PURPOSE, AgenticLLMAgent, _take_purpose, _tool_schemas, _with_purpose
from inference.models import ToolCall

_BASH = {
    "type": "function",
    "function": {
        "name": "bash",
        "description": "Run a command",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]},
    },
}


def test_every_tool_offers_an_optional_purpose_and_the_tools_own_schema_is_not_changed() -> None:
    schema = _with_purpose(_BASH)

    parameters = schema["function"]["parameters"]
    assert PURPOSE in parameters["properties"]
    assert parameters["required"] == ["command"]  # optional: a model may leave it out
    assert PURPOSE not in _BASH["function"]["parameters"]["properties"]
    assert all(PURPOSE in item["function"]["parameters"]["properties"] for item in _tool_schemas({}))


def test_the_tool_never_gets_the_purpose() -> None:
    call = ToolCall(name="bash", call_id="c1", params={"command": "ls", PURPOSE: "  List   the\nnotes  "})

    _take_purpose(call)

    assert call.params == {"command": "ls"}
    assert call.purpose == "List the notes"


def test_a_call_without_a_purpose_has_none() -> None:
    call = ToolCall(name="bash", call_id="c1", params={"command": "ls"})

    _take_purpose(call)

    assert call.purpose == ""


def test_the_history_keeps_the_purpose_so_the_model_goes_on_writing_it() -> None:
    call = ToolCall(name="bash", call_id="c1", params={"command": "ls"}, purpose="List the notes")
    messages: list[dict] = []

    AgenticLLMAgent._append_tool_call_exchange(None, messages, [(call, "ok", True)])  # type: ignore[arg-type]

    arguments = json.loads(messages[0]["tool_calls"][0]["function"]["arguments"])
    assert arguments == {"command": "ls", PURPOSE: "List the notes"}
