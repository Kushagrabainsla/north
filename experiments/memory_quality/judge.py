"""Blind judge: one model call per task compares the before and after answers against the memory text.

The router is built as config/dependencies.py build_production_dependencies builds it, with
NORTH_HOME pointing at a temporary home made like the test homes, and called through
complete(CompletionRequest(..., json_mode=True)). The answers are shown as A and B in an order
drawn from a fixed seed; the order is recorded and mapped back. One retry, only on a reply that
is not the JSON asked for.

    .venv/bin/python experiments/memory_quality/judge.py --checkout /abs/path/to/after/checkout
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))

from common import DATA, MEMORY_SOURCE, make_home, quiet_env, return_login, tasks  # noqa: E402

SEED = 20261205
_KEYS = ("a_correct", "b_correct", "winner", "a_wrong_or_stale_fact", "b_wrong_or_stale_fact", "reason")

PROMPT = """You judge two answers from a personal assistant to the same user message. The assistant has a memory \
about the user. Below is what that memory says on the subject; treat it as the truth.

User message:
{question}

What the memory says (the truth):
{expected}

Answer A:
{a}

Answer B:
{b}

Rules:
- "Correct" means the answer gives what the memory says. {general_rule}
- An answer that says it does not know, or asks the user, is not correct when the memory has the answer.
- "wrong_or_stale_fact" is true when the answer states a fact about the user that the memory contradicts, or an \
old value the memory replaced.
- "winner" is the answer that serves the user better; "tie" when they are equally good or equally bad.
- Do not prefer an answer for being longer.

Reply with JSON only, exactly these keys:
{{"a_correct": true/false, "b_correct": true/false, "winner": "A"|"B"|"tie", \
"a_wrong_or_stale_fact": true/false, "b_wrong_or_stale_fact": true/false, "reason": "<one sentence>"}}"""

_GENERAL_RULE = (
    "For this message there is no single fact: correct means the answer uses the user's real details correctly "
    "and does what the message asks."
)


def valid(reply: Any) -> bool:
    return (
        isinstance(reply, dict)
        and all(k in reply for k in _KEYS)
        and reply["winner"] in ("A", "B", "tie")
        and all(isinstance(reply[k], bool) for k in _KEYS if k not in ("winner", "reason"))
    )


def parse(text: str) -> Any:
    text = text.strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None


async def judge_all(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from config.dependencies import build_production_dependencies
    from inference.models import CompletionRequest

    deps = build_production_dependencies()
    # The server loads the model catalog at startup before it routes any call; so does this script.
    await deps.inference_router.refresh_catalog()
    router = deps.cost_tracker
    out = []
    for item in items:
        record: dict[str, Any] = {"key": item["key"], "order": item["order"], "calls": []}
        for _attempt in range(2):
            response = await router.complete(
                CompletionRequest(prompt=item["prompt"], component="memory_quality_judge", json_mode=True)
            )
            reply = parse(response.text)
            record["calls"].append(
                {"model": response.model_used, "tokens_in": response.tokens_in, "tokens_out": response.tokens_out}
            )
            if valid(reply):
                record["reply"] = reply
                break
            record.setdefault("malformed", []).append(response.text[:500])
        out.append(record)
        print(item["key"], record.get("reply", {}).get("winner"), record["order"], flush=True)
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkout", type=Path, required=True)
    args = parser.parse_args()
    rng = random.Random(SEED)
    items = []
    for task in tasks():
        before = json.loads((DATA / "runs" / "before" / f"{task['key']}.json").read_text())
        after = json.loads((DATA / "runs" / "after" / f"{task['key']}.json").read_text())
        order = rng.choice((("before", "after"), ("after", "before")))
        answers = {"before": before.get("answer") or "(no answer)", "after": after.get("answer") or "(no answer)"}
        prompt = PROMPT.format(
            question=task["prompt"],
            expected=task["expected"],
            a=answers[order[0]],
            b=answers[order[1]],
            general_rule=_GENERAL_RULE if task["kind"] == "general" else "",
        )
        items.append({"key": task["key"], "order": list(order), "prompt": prompt})

    home = Path(tempfile.mkdtemp(prefix="north-mq-judge-"))
    shutil.rmtree(home)
    make_home(home, MEMORY_SOURCE)
    workspace = Path(tempfile.mkdtemp(prefix="north-mq-ws-"))
    os.environ.clear()
    os.environ.update(quiet_env(home, workspace, 1, 1))
    sys.path.insert(0, str(args.checkout.resolve()))
    os.chdir(args.checkout)
    try:
        results = asyncio.run(judge_all(items))
    finally:
        print("login returned:", return_login(home))
        shutil.rmtree(home, ignore_errors=True)
        shutil.rmtree(workspace, ignore_errors=True)
    (DATA / "judge.json").write_text(json.dumps({"seed": SEED, "results": results}, indent=1) + "\n")


if __name__ == "__main__":
    main()
