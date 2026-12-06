"""Join the runs and the judge's verdicts, write results.json, and print the numbers.

.venv/bin/python experiments/memory_quality/report.py
"""

from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))

from common import DATA, tasks  # noqa: E402


def calls_of(run: dict[str, Any]) -> dict[str, int]:
    remote = [c for c in run.get("model_calls", {}).get("list", []) if c.get("output") != "embed"]
    task_id = run.get("task_id")
    task = sum(1 for c in remote if c["task_id"] == task_id and c["output"] != "memory_use")
    return {"task": task, "background": len(remote) - task}


def verdict(judged: dict[str, Any]) -> dict[str, Any]:
    reply, order = judged.get("reply"), judged["order"]
    if not reply:
        return {"judged": False}
    side = {order[0]: "a", order[1]: "b"}
    winner = {"A": order[0], "B": order[1], "tie": "tie"}[reply["winner"]]
    return {
        "judged": True,
        "before_correct": reply[f"{side['before']}_correct"],
        "after_correct": reply[f"{side['after']}_correct"],
        "before_wrong_or_stale": reply[f"{side['before']}_wrong_or_stale_fact"],
        "after_wrong_or_stale": reply[f"{side['after']}_wrong_or_stale_fact"],
        "winner": winner,
        "reason": reply["reason"],
    }


def main() -> None:
    judge = {r["key"]: r for r in json.loads((DATA / "judge.json").read_text())["results"]}
    rows = []
    for task in tasks():
        row: dict[str, Any] = {"key": task["key"], "kind": task["kind"], "prompt": task["prompt"]}
        for arm in ("before", "after"):
            run = json.loads((DATA / "runs" / arm / f"{task['key']}.json").read_text())
            row[arm] = {
                "answer": run.get("answer", ""),
                "status": run.get("status"),
                "error": run.get("error"),
                "cancelled": bool(run.get("cancelled")),
                "seconds": run.get("seconds"),
                "tokens_in": run.get("tokens_in"),
                "tokens_out": run.get("tokens_out"),
                "tools": run.get("tools", []),
                "models": sorted({m for a in run.get("agents", []) for m in (a.get("models_used") or [])}),
                "model_calls": calls_of(run),
            }
        row["judge"] = {"order": judge[task["key"]]["order"], **verdict(judge[task["key"]])}
        row["judge_calls"] = len(judge[task["key"]]["calls"])
        rows.append(row)

    def count(kind: str, arm: str, key: str) -> int:
        return sum(1 for r in rows if r["kind"] in kind and r["judge"].get(f"{arm}_{key}"))

    memory_kinds, general = ("fact", "note"), ("general",)
    summary: dict[str, Any] = {}
    for label, kinds in (("memory_questions", memory_kinds), ("general_prompts", general)):
        part = [r for r in rows if r["kind"] in kinds]
        summary[label] = {
            "n": len(part),
            "correct_before": count(kinds, "before", "correct"),
            "correct_after": count(kinds, "after", "correct"),
            "wrong_or_stale_before": count(kinds, "before", "wrong_or_stale"),
            "wrong_or_stale_after": count(kinds, "after", "wrong_or_stale"),
            "after_wins": sum(1 for r in part if r["judge"].get("winner") == "after"),
            "after_losses": sum(1 for r in part if r["judge"].get("winner") == "before"),
            "ties": sum(1 for r in part if r["judge"].get("winner") == "tie"),
        }
    for arm in ("before", "after"):
        summary[f"median_seconds_{arm}"] = statistics.median(r[arm]["seconds"] or 0 for r in rows)
        summary[f"median_tokens_in_{arm}"] = statistics.median(r[arm]["tokens_in"] or 0 for r in rows)
        summary[f"task_model_calls_{arm}"] = sum(r[arm]["model_calls"]["task"] for r in rows)
        summary[f"background_model_calls_{arm}"] = sum(r[arm]["model_calls"]["background"] for r in rows)
    with_search = [r for r in rows if "search_memory" in r["after"]["tools"]]
    summary["after_search_memory_tasks"] = len(with_search)
    summary["after_search_memory_correct"] = sum(1 for r in with_search if r["judge"].get("after_correct"))
    summary["judge_model_calls"] = sum(r["judge_calls"] for r in rows)
    warm = {}
    for arm in ("before", "after"):
        file = DATA / "templates" / arm / "warmup.json"
        warm[arm] = json.loads(file.read_text())["model_calls"] if file.exists() else None
    summary["warmup_model_calls"] = warm
    summary["failed_or_cancelled"] = [
        {"key": r["key"], "arm": arm, "status": r[arm]["status"], "error": r[arm]["error"]}
        for r in rows
        for arm in ("before", "after")
        if r[arm]["error"] or r[arm]["status"] != "completed"
    ]
    result = {"summary": summary, "tasks": rows}
    (DATA / "results.json").write_text(json.dumps(result, indent=1, default=str) + "\n")
    print(json.dumps(summary, indent=1))
    for r in rows:
        j = r["judge"]
        print(
            f"\n[{r['key']}] {r['prompt']}\n  winner={j.get('winner')} before_ok={j.get('before_correct')} "
            f"after_ok={j.get('after_correct')} "
            f"stale b/a={j.get('before_wrong_or_stale')}/{j.get('after_wrong_or_stale')}"
            f"\n  reason: {j.get('reason')}\n  after tools: {r['after']['tools']}  before tools: {r['before']['tools']}"
            f"\n  BEFORE: {r['before']['answer'][:400]!r}\n  AFTER: {r['after']['answer'][:400]!r}"
        )


if __name__ == "__main__":
    main()
