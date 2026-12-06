"""Shared parts of the answer-quality test: where the data is, which tasks run, and how a test home is made.

No personal data is in this file. The questions and the memory copy are read at run time from
~/.north/experiments/, and every result is written there too.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Any

REAL_HOME = Path.home() / ".north"
DATA = REAL_HOME / "experiments" / "memory_quality"
QUESTIONS = REAL_HOME / "experiments" / "memory_check" / "questions.json"
MEMORY_SOURCE = REAL_HOME / "manual-backups" / "before-recall-update-20261205"
MEMORY_DBS = ("facts.db", "episodic.db", "memory.db", "memory_use.db")
LOGIN = Path("credentials") / "openai_codex.json"

ARMS = {
    "before": {"commit": "520fc05e"},
    "after": {"commit": "fb814230"},
}

# Which tasks run, read at run time because the questions are the user's own:
# {"fact_question_indexes": [...], "note_question_indexes": [...],
#  "general_prompts": [{"prompt": "...", "notes_matching": "<word, or empty>"}]}
# The indexes point into QUESTIONS. Chosen for this run: the eight fact questions the memory check
# on old main got wrong or found only through the profile (the three misses first), two note
# questions, and two general prompts that read the whole memory.
TASK_CHOICE = DATA / "tasks.json"


def copy_db(src: Path, dst: Path) -> None:
    """Copy a SQLite file through the backup API, with the source opened read-only."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.unlink(missing_ok=True)
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def provider_keys(env_text: str) -> str:
    """Only the lines that let north reach a model (as experiments/harness_benchmark/runners.py)."""
    return "".join(f"{line}\n" for line in env_text.splitlines() if re.match(r"NORTH_\w+_API_KEY=", line.strip()))


def make_home(home: Path, memory_from: Path) -> None:
    """A test home: the model login, provider keys, safe settings without browser profiles, and the memory copy.

    Nothing else is copied: no mcp.json, jobs.db, flows, Telegram token or secrets.json.
    """
    (home / "credentials").mkdir(parents=True)
    shutil.copy2(REAL_HOME / LOGIN, home / LOGIN)
    settings = json.loads((REAL_HOME / "settings.json").read_text())
    settings["browser_profiles"] = []
    settings["autonomy"] = "safe"
    (home / "settings.json").write_text(json.dumps(settings, indent=2) + "\n")
    if (REAL_HOME / ".env").exists():
        (home / ".env").write_text(provider_keys((REAL_HOME / ".env").read_text()))
        (home / ".env").chmod(0o600)
    for name in MEMORY_DBS:
        if (memory_from / name).exists():
            copy_db(memory_from / name, home / name)


def return_login(home: Path) -> bool:
    """If this run renewed the login, hand the new one back (as runners.py does)."""
    used, real = home / LOGIN, REAL_HOME / LOGIN
    if not used.exists() or used.read_bytes() == real.read_bytes():
        return False
    if used.stat().st_mtime <= real.stat().st_mtime:
        return False
    os.replace(shutil.copy2(used, real.with_suffix(".bench-new")), real)
    return True


def quiet_env(home: Path, workspace: Path, port: int, callback_port: int) -> dict[str, str]:
    """The server's environment: its own home and ports, and the background learning turned off.

    - NORTH_AUTONOMOUS_BACKGROUND_TASKS_ENABLED=false: no task-end notes (TaskEndLearning is
      registered only with the background tasks), no skill learning, no hourly flows, no
      schedules, no startup fact upkeep, no callback server.
    - NORTH_EXTRACTION_MAX_DAILY_COST_USD=0: the fact-learning run at each task end stops at its
      budget check, before any model call.
    - NORTH_ONBOARDING_ENABLED=false: no reading of personal files.
    The workspace is an empty temporary folder, so the note writer also skips the task.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("NORTH_")}
    env.update(
        {
            "NORTH_HOME": str(home),
            "NORTH_NORTH_WORKSPACE": str(workspace),
            "NORTH_NORTH_ORCHESTRATOR_URL": f"http://127.0.0.1:{port}",
            "NORTH_LOG_TO_HOME": "1",
            "NORTH_CALLBACK_PORT": str(callback_port),
            "NORTH_AUTONOMOUS_BACKGROUND_TASKS_ENABLED": "false",
            "NORTH_EXTRACTION_MAX_DAILY_COST_USD": "0",
            "NORTH_ONBOARDING_ENABLED": "false",
        }
    )
    return env


def tasks() -> list[dict[str, Any]]:
    """The chosen tasks, each with the memory text the judge compares against.

    Fact questions: the expected facts' text. Note questions: the expected note. General prompts:
    the profile (user.md), plus the notes that contain the prompt's `notes_matching` word.
    """
    questions = json.loads(QUESTIONS.read_text())
    choice = json.loads(TASK_CHOICE.read_text())
    facts = _rows(MEMORY_SOURCE / "facts.db", "SELECT id, content FROM context_facts")
    notes = _rows(MEMORY_SOURCE / "episodic.db", "SELECT id, summary FROM episodes")
    docs = _rows(MEMORY_SOURCE / "memory.db", "SELECT document, content FROM context_documents")
    out: list[dict[str, Any]] = []
    for i, index in enumerate(choice["fact_question_indexes"]):
        q = questions["fact_questions"][index]
        expected = "\n".join(facts[f] for f in q["fact_ids"])
        out.append({"key": f"fact{i + 1}", "kind": "fact", "prompt": q["question"], "expected": expected})
    for i, index in enumerate(choice["note_question_indexes"]):
        q = questions["note_questions"][index]
        out.append({"key": f"note{i + 1}", "kind": "note", "prompt": q["question"], "expected": notes[q["note_id"]]})
    for i, general in enumerate(choice["general_prompts"]):
        expected = "## User profile (user.md)\n" + docs["user.md"]
        word = general.get("notes_matching", "").lower()
        if word:
            matching = [text for text in notes.values() if word in text.lower()]
            expected += f"\n\n## Task notes that contain '{word}'\n" + "\n\n".join(matching)
        out.append({"key": f"general{i + 1}", "kind": "general", "prompt": general["prompt"], "expected": expected})
    return out


def _rows(db: Path, sql: str) -> dict[str, str]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return dict(conn.execute(sql).fetchall())
    finally:
        conn.close()
