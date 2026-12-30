"""Two live Codex calls per arm: is the system prompt read from the cache on the second call?

Models from GPT-6.2 (Sol, Astra) put the `instructions` field after `input`, where
nothing is cached. OpenAI's guide says to send that text as a developer message at
the start of `input`. This probe checks that on the Codex plan, which is not the
public API.

Call 1 sends north's system prompt file, 12 real tool schemas and a task.
Call 2 sends the same plus the model's reply and one more user line, in the same
session. What call 2 reads from the cache shows which part of call 1 was kept.
About 20k input tokens per arm, from the Codex plan.

Arms:
    field          what north sent before: the system prompt in the `instructions` field
    first-message  what north sends now: the system prompt as a developer message, first in `input`
    both           a one-line `instructions` field, and the system prompt as the first message

Run:
    .venv/bin/python -m experiments.codex_prompt_cache.instructions_place --arm field first-message
"""

from __future__ import annotations

import argparse
import asyncio
import uuid
from pathlib import Path
from typing import Any

from experiments.codex_prompt_cache.probe import task_message, tool_sets
from inference.codex_auth import CodexCredentialProvider
from inference.providers.openai_codex import OpenAICodexProvider, _message_items, _tool_definition

MODEL = "gpt-6.3-astra"
_SHORT_INSTRUCTIONS = "Follow the developer message."
_FOLLOW_UP = "Reply with the single word OK again."
_SYSTEM_PROMPT = Path(__file__).resolve().parents[2] / "agents" / "north" / "prompts" / "system.md"


def system_prompt() -> str:
    """North's system prompt file: a fixed text of about 3,400 tokens."""
    return _SYSTEM_PROMPT.read_text(encoding="utf-8")


def request_body(model: str, arm: str, system: str, turns: list[dict], tools: list[dict]) -> dict[str, Any]:
    """The request for one arm. *turns* has no system message, so the arm alone places the system prompt."""
    items = _message_items(turns)
    body: dict[str, Any] = {
        "model": model,
        "store": False,
        "stream": True,
        "tools": [_tool_definition(tool) for tool in tools],
        "tool_choice": "auto",
        "parallel_tool_calls": True,
    }
    if arm == "field":
        body["instructions"] = system
        body["input"] = items
        return body
    developer = {"role": "developer", "content": [{"type": "input_text", "text": system}]}
    body["input"] = [developer, *items]
    if arm == "both":
        body["instructions"] = _SHORT_INSTRUCTIONS
    return body


async def run(model: str, arm: str, pause: float) -> dict[str, Any]:
    session = f"probe-{uuid.uuid4().hex}"
    system = system_prompt()
    tools, _ = tool_sets()
    turns = [{"role": "user", "content": task_message(uuid.uuid4().hex)}]
    provider = OpenAICodexProvider(CodexCredentialProvider())
    try:
        first = await provider._stream(model, request_body(model, arm, system, turns, tools), session=session)
        await asyncio.sleep(pause)
        reply = {"role": "assistant", "content": first["text"] or "OK"}
        turns = [*turns, reply, {"role": "user", "content": _FOLLOW_UP}]
        second = await provider._stream(model, request_body(model, arm, system, turns, tools), session=session)
    finally:
        await provider.aclose()
    return {
        "first_in": first["tokens_in"],
        "first_cached": first["cached_tokens"],
        "second_in": second["tokens_in"],
        "second_cached": second["cached_tokens"],
        "reply": (second["text"] or "").strip()[:20],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arm", choices=("field", "first-message", "both"), nargs="+", default=("field",))
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--pause", type=float, default=6.0, help="Seconds between call 1 and call 2.")
    args = parser.parse_args()
    print(f"model {args.model}")
    print("arm            first_in  first_cached  second_in  second_cached  not_read  reply")
    for arm in args.arm:
        try:
            result = asyncio.run(run(args.model, arm, args.pause))
        except Exception as exc:
            print(f"{arm:<13} FAILED: {type(exc).__name__}: {str(exc)[:300]}")
            continue
        not_read = result["first_in"] - result["second_cached"]
        print(
            f"{arm:<13} {result['first_in']:>9,} {result['first_cached']:>13,} {result['second_in']:>10,} "
            f"{result['second_cached']:>14,} {not_read:>9,}  {result['reply']}"
        )


if __name__ == "__main__":
    main()
