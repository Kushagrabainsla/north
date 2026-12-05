"""One-time setup for the memory check: the user's questions and a copy of the live memory.

Both come from the user's own memory, so they go to ~/.north/experiments/memory_check/,
never into the repo.

1. Questions: the source is a script that defines FACT_QS (a list of (question,
   [expected fact ids])) and NOTE_QS (a list of (question, expected note id)). The
   script is parsed, not run. Output: questions.json.
2. Live memory (optional, --live DIR): copies facts.db, episodic.db, memory.db,
   memory_use.db and tasks/tasks.db from DIR into live/, through the SQLite backup
   API with the source opened read-only. Give DIR as a copy of ~/.north, not ~/.north.

    .venv/bin/python experiments/memory_check/setup_data.py /path/to/recall_test.py [--live DIR]
"""

from __future__ import annotations

import argparse
import ast
import json
import sqlite3
from pathlib import Path

DATA = Path.home() / ".north" / "experiments" / "memory_check"
LIVE_FILES = ("facts.db", "episodic.db", "memory.db", "memory_use.db", "tasks/tasks.db")


def read_lists(source: Path) -> dict[str, list]:
    tree = ast.parse(source.read_text())
    found: dict[str, list] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in ("FACT_QS", "NOTE_QS"):
                found[name] = ast.literal_eval(node.value)
    missing = {"FACT_QS", "NOTE_QS"} - found.keys()
    if missing:
        raise SystemExit(f"{source} does not define {', '.join(sorted(missing))}")
    return found


def write_questions(source: Path) -> None:
    lists = read_lists(source)
    questions = {
        "fact_questions": [{"question": q, "fact_ids": list(ids)} for q, ids in lists["FACT_QS"]],
        "note_questions": [{"question": q, "note_id": nid} for q, nid in lists["NOTE_QS"]],
    }
    out = DATA / "questions.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(questions, indent=1) + "\n")
    facts, notes = len(questions["fact_questions"]), len(questions["note_questions"])
    print(f"wrote {facts} fact and {notes} note questions to {out}")


def copy_live(src_dir: Path) -> None:
    src_dir = src_dir.resolve()
    if src_dir == (Path.home() / ".north").resolve():
        raise SystemExit("give a copy of ~/.north, not the live directory itself")
    for name in LIVE_FILES:
        src = src_dir / name
        if not src.exists():
            print(f"skip {name}: not in {src_dir}")
            continue
        dst = DATA / "live" / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.unlink(missing_ok=True)
        with sqlite3.connect(f"file:{src}?mode=ro", uri=True) as source, sqlite3.connect(dst) as target:
            source.backup(target)
        print(f"copied {name} to {dst}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("questions_source", type=Path, help="script that defines FACT_QS and NOTE_QS")
    parser.add_argument("--live", type=Path, help="dir with a copy of the live memory")
    args = parser.parse_args()
    write_questions(args.questions_source)
    if args.live:
        copy_live(args.live)


if __name__ == "__main__":
    main()
