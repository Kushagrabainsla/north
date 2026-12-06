"""Run the twelve tasks on one arm: a fresh north server from the arm's checkout for each task.

Each task gets its own temporary home (made by common.make_home from the arm's warmed memory),
its own free ports, an empty temporary workspace and a new conversation, so nothing one task
does reaches the next. The user's live north (its port, ~/.north/*.db, its processes) is never
touched. A task that already has a finished result is skipped, so a stopped run can go on.

    .venv/bin/python experiments/memory_quality/run.py --arm before --checkout /abs/path/to/checkout
"""

from __future__ import annotations

import argparse
import json
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).parent))

from common import DATA, make_home, quiet_env, return_login, tasks  # noqa: E402

_DONE = {"completed", "failed", "cancelled", "dead", "timed_out", "error"}
_BOOT_TIMEOUT_S = 180
_TASK_LIMIT_S = 240
_POLL_S = 3
# After the task ends, the memory-use judge may still run in the background; wait for the ledger to go quiet.
_SETTLE_S = 15
_SETTLE_MAX_S = 90


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def secret(home: Path, deadline: float) -> str:
    while time.monotonic() < deadline:
        file = home / "secret.key"
        if file.exists() and file.read_text().strip():
            return file.read_text().strip()
        time.sleep(0.5)
    raise TimeoutError("north wrote no secret")


def wait_up(client: httpx.Client, process: subprocess.Popen, deadline: float) -> None:
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"north exited at start with code {process.returncode}")
        try:
            if client.get("/orchestrator/tasks").status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(1)
    raise TimeoutError("north did not start")


def model_calls(home: Path) -> list[dict[str, Any]]:
    """Every model call this server made, from its own ledger file (read after it stopped)."""
    db = home / "ledger.db"
    if not db.exists():
        return []
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT task_id, agent, output, model_used, tokens_in, tokens_out FROM ledger "
            "WHERE action = 'inference_call' ORDER BY timestamp"
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def count_calls(client: httpx.Client) -> int:
    rows = client.get("/orchestrator/ledger", params={"limit": 2000}).raise_for_status().json()
    return sum(1 for r in rows if r.get("action") == "inference_call")


def tools_of(events: list[dict[str, Any]], ledger: list[dict[str, Any]]) -> list[str]:
    names = [
        str((e.get("data") or e.get("payload") or {}).get("tool"))
        for e in events
        if e.get("event", e.get("type")) == "tool_called"
    ]
    if not names:
        for row in ledger:
            if row.get("action") == "agent_completed":
                payload = row.get("payload") or {}
                names += [str(t) for t in payload.get("tools_called", []) or payload.get("tools", []) or []]
    return [n for n in names if n and n != "None"]


def drive(client: httpx.Client, task: dict[str, Any], workspace: Path, out: dict[str, Any]) -> None:
    body = {"title": f"mq {task['key']}", "source": "cli", "workspace": str(workspace)}
    conversation = client.post("/web/api/conversations", json=body).raise_for_status().json()["id"]
    started = time.monotonic()
    turn = client.post(f"/web/api/conversations/{conversation}/turns", json={"prompt": task["prompt"]})
    if turn.status_code not in (200, 202):
        out["error"] = f"north refused the prompt: {turn.status_code} {turn.text[:300]}"
        return
    task_id = turn.json()["task_id"]
    out["task_id"] = task_id
    status = "pending"
    while time.monotonic() - started < _TASK_LIMIT_S:
        status = client.get(f"/orchestrator/task/{task_id}").raise_for_status().json()["status"].lower()
        if status in _DONE:
            break
        time.sleep(_POLL_S)
    else:
        client.delete(f"/orchestrator/task/{task_id}")
        out["error"] = f"cancelled at the {_TASK_LIMIT_S}s limit (last status {status})"
        out["cancelled"] = True
    out["seconds"] = round(time.monotonic() - started, 1)
    out["status"] = status
    # Let background calls (the memory-use judge) finish, so the count is whole.
    last, quiet_since, settle_start = -1, time.monotonic(), time.monotonic()
    while time.monotonic() - settle_start < _SETTLE_MAX_S:
        now = count_calls(client)
        if now != last:
            last, quiet_since = now, time.monotonic()
        elif time.monotonic() - quiet_since >= _SETTLE_S:
            break
        time.sleep(3)
    ledger = client.get("/orchestrator/ledger", params={"task_id": task_id, "limit": 500}).raise_for_status().json()
    runs = client.get(f"/orchestrator/tasks/{task_id}/runs").raise_for_status().json()
    events: list[dict[str, Any]] = []
    for run in runs:
        events += client.get(f"/orchestrator/runs/{run['run_id']}/events").raise_for_status().json()
    out["answer"] = next(
        (str(e["output"]) for e in reversed(ledger) if e.get("action") == "agent_completed" and e.get("output")), ""
    ) or next((str(e["output"]) for e in ledger if e.get("action") == "agent_completed" and e.get("output")), "")
    out["tokens_in"] = int(sum(float(r.get("tokens_in") or 0) for r in runs))
    out["tokens_out"] = int(sum(float(r.get("tokens_out") or 0) for r in runs))
    out["tools"] = tools_of(events, ledger)
    out["agents"] = [{k: r.get(k) for k in ("agent", "status", "models_used", "tokens_in", "tokens_out")} for r in runs]
    out["approval_rows"] = [r.get("action") for r in ledger if "approval" in str(r.get("action", ""))]
    out["raw"] = {"ledger": ledger, "runs": runs, "events": events}
    if status != "completed" and not out.get("error"):
        out["error"] = f"north ended as {status}"


def run_task(arm: str, checkout: Path, task: dict[str, Any], log_dir: Path) -> dict[str, Any]:
    home = Path(tempfile.mkdtemp(prefix=f"north-mq-{arm}-"))
    shutil.rmtree(home)
    make_home(home, DATA / "templates" / arm)
    workspace = Path(tempfile.mkdtemp(prefix="north-mq-ws-"))
    port, callback_port = free_port(), free_port()
    out: dict[str, Any] = {"arm": arm, "key": task["key"], "kind": task["kind"], "prompt": task["prompt"]}
    server_log = log_dir / f"{task['key']}.server.log"
    with server_log.open("w") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "orchestrator.app:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=checkout,
            env=quiet_env(home, workspace, port, callback_port),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    try:
        deadline = time.monotonic() + _BOOT_TIMEOUT_S
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60) as client:
            client.headers["X-North-Secret"] = secret(home, deadline)
            wait_up(client, process, deadline)
            drive(client, task, workspace, out)
    except (RuntimeError, TimeoutError, httpx.HTTPError, KeyError) as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if process.poll() is not None:
            out["server_exit_code"] = process.returncode
        process.terminate()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
        out["login_returned"] = return_login(home)
        calls = model_calls(home)
        task_id = out.get("task_id")
        # Local embedding calls run on this Mac and spend no model credit, so they are listed but not counted.
        remote = [c for c in calls if c["output"] != "embed"]
        out["model_calls"] = {
            "task": sum(1 for c in remote if c["task_id"] == task_id and c["output"] != "memory_use"),
            "background": sum(1 for c in remote if not (c["task_id"] == task_id and c["output"] != "memory_use")),
            "local_embed": len(calls) - len(remote),
            "list": calls,
        }
        if (home / "north.log").exists():
            shutil.copy2(home / "north.log", log_dir / f"{task['key']}.north.log")
        shutil.rmtree(home, ignore_errors=True)
        shutil.rmtree(workspace, ignore_errors=True)
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--arm", choices=("before", "after"), required=True)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--only", help="comma-separated task keys")
    args = parser.parse_args()
    out_dir = DATA / "runs" / args.arm
    out_dir.mkdir(parents=True, exist_ok=True)
    only = set(args.only.split(",")) if args.only else None
    for task in tasks():
        if only and task["key"] not in only:
            continue
        file = out_dir / f"{task['key']}.json"
        if file.exists() and json.loads(file.read_text()).get("status") == "completed":
            print(f"{args.arm} {task['key']}: kept the earlier answer", flush=True)
            continue
        result = run_task(args.arm, args.checkout.resolve(), task, out_dir)
        file.write_text(json.dumps(result, indent=1, default=str) + "\n")
        print(
            f"{args.arm} {task['key']}: {result.get('status')} {result.get('seconds')}s "
            f"tools={result.get('tools')} calls={ {k: v for k, v in result['model_calls'].items() if k != 'list'} } "
            f"error={result.get('error')}",
            flush=True,
        )


if __name__ == "__main__":
    main()
