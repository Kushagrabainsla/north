"""Prepare one arm's memory once: the startup fact upkeep that arm's server would run, on its own copy.

The task servers run with the background tasks off (no learning), so the upkeep a normal start
does (re-embed, merge duplicates, date facts, rebuild the profile) is done here once, with the
arm's own code, and every task of the arm starts from the result.

    .venv/bin/python experiments/memory_quality/warmup.py --arm after --checkout /abs/path/to/checkout
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from common import DATA, MEMORY_DBS, MEMORY_SOURCE, copy_db, make_home, quiet_env, return_login  # noqa: E402


async def upkeep(arm: str) -> None:
    from config.dependencies import build_production_dependencies

    deps = build_production_dependencies()
    if arm == "before":
        from orchestrator.app import _refresh_fact_store

        await _refresh_fact_store(deps.fact_store, deps.context_store)
    else:
        await deps.memory.maintain()


def model_calls(home: Path) -> list[dict[str, object]]:
    db = home / "ledger.db"
    if not db.exists():
        return []
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(ledger)")]
        rows = conn.execute("SELECT * FROM ledger WHERE action = 'inference_call'").fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()
    return [{k: v for k, v in zip(cols, row, strict=True) if k in ("agent", "output", "model_used")} for row in rows]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--arm", choices=("before", "after"), required=True)
    parser.add_argument("--checkout", type=Path, required=True)
    args = parser.parse_args()

    home = Path(tempfile.mkdtemp(prefix=f"north-mq-warm-{args.arm}-"))
    shutil.rmtree(home)
    make_home(home, MEMORY_SOURCE)
    workspace = Path(tempfile.mkdtemp(prefix="north-mq-ws-"))
    os.environ.clear()
    os.environ.update(quiet_env(home, workspace, 1, 1))
    sys.path.insert(0, str(args.checkout.resolve()))
    os.chdir(args.checkout)
    try:
        asyncio.run(upkeep(args.arm))
        calls = model_calls(home)
        out = DATA / "templates" / args.arm
        out.mkdir(parents=True, exist_ok=True)
        for name in MEMORY_DBS:
            copy_db(home / name, out / name)
        report = {"arm": args.arm, "model_calls": len(calls), "calls": calls}
        (out / "warmup.json").write_text(json.dumps(report, indent=1) + "\n")
        print(json.dumps({"arm": args.arm, "model_calls": len(calls)}))
    finally:
        print("login returned:", return_login(home))
        shutil.rmtree(home, ignore_errors=True)
        shutil.rmtree(workspace, ignore_errors=True)


if __name__ == "__main__":
    main()
