"""Memory check: how well north's memory search finds the right memory.

Run it before and after each memory change, on the same data:

    .venv/bin/python experiments/memory_check/run.py --label main [checkout]

The checkout defaults to the one that holds this file. Give another checkout (for
example a branch worktree) to measure its product code with this same check.

Three parts, all through the product code (FactStore, LocalMemoryGateway.recall):

1. LongMemEval search. A fixed-seed sample of questions from the public benchmark,
   balanced across question types. For each question, a fresh FactStore holds every
   haystack turn as one fact. recall() must return an evidence turn (turn hit) or a
   turn from an answer session (session hit).
2. The user's own questions on a copy of the live memory: is the expected fact
   recalled (or shown in the profile), is the expected note recalled.
3. Memory size: len(recall().render()) for the real prompts of recent runs.

Personal data is never read from or written to the repo. The user's questions come
from ~/.north/experiments/memory_check/questions.json (see setup_data.py). The live
memory copy is read from --live and copied to a temp dir before use. Results go to
~/.north/experiments/memory_check/results/<label>.json.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import hashlib
import inspect
import json
import logging
import multiprocessing as mp
import os
import random
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import numpy as np

DATA = Path.home() / ".north" / "experiments" / "memory_check"
LONGMEMEVAL = Path.home() / ".north" / "experiments" / "longmemeval_s_cleaned.json"
SINCE = "2026-11-28"
LIVE_DBS = ("facts.db", "episodic.db", "memory.db", "memory_use.db")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("checkout", nargs="?", default=str(Path(__file__).resolve().parents[2]))
    parser.add_argument("--label", required=True, help="name of the result file")
    parser.add_argument("--sample", type=int, default=60, help="LongMemEval questions")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--longmemeval", type=Path, default=LONGMEMEVAL)
    parser.add_argument("--live", type=Path, default=DATA / "live", help="dir with a copy of the live memory")
    parser.add_argument("--since", default=SINCE, help="part 3 uses runs started on or after this day")
    parser.add_argument("--skip", choices=("longmemeval", "live"), action="append", default=[])
    parser.add_argument("--workers", type=int, default=max(1, min(4, (os.cpu_count() or 2) // 2)))
    return parser.parse_args()


ARGS = parse_args()
REPO = Path(ARGS.checkout).resolve()
sys.path.insert(0, str(REPO))
logging.basicConfig(level=logging.ERROR)

import memory  # noqa: E402
from inference.models import EmbedRequest  # noqa: E402
from inference.providers.local_embeddings import DEFAULT_MODEL_ID, LocalEmbeddingProvider  # noqa: E402
from memory import LocalMemoryGateway, SQLiteContextStore  # noqa: E402
from memory.episodic import EpisodicStore  # noqa: E402
from memory.facts import FactStore  # noqa: E402

try:
    from memory.use_store import MemoryUseStore  # noqa: E402
except ImportError:  # an older checkout
    MemoryUseStore = None  # type: ignore[assignment,misc]
try:
    from utils.db import close_all_pools  # noqa: E402
except ImportError:
    close_all_pools = None  # type: ignore[assignment]
try:
    from memory.facts import _contains_secret  # noqa: E402
except ImportError:
    from utils.secrets import contains_secret as _contains_secret  # type: ignore[no-redef]  # noqa: E402


# ---------------------------------------------------------------- embeddings


def text_key(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()


def embedder_fingerprint() -> str:
    """The model id and the encoder code of the measured checkout: a change to either is a new cache."""
    from inference.providers import local_embeddings, onnx_encoder

    parts = [DEFAULT_MODEL_ID, inspect.getsource(local_embeddings), inspect.getsource(onnx_encoder)]
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


def cache_file() -> Path:
    return DATA / "embeddings" / f"{embedder_fingerprint()}.npz"


def load_cache() -> dict[str, Any]:
    path = cache_file()
    if not path.exists():
        return {}
    with np.load(path) as stored:
        return dict(zip((k.decode() for k in stored["keys"]), stored["vectors"], strict=True))


def save_cache(cache: dict[str, Any]) -> None:
    path = cache_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    keys = list(cache)
    tmp = path.with_suffix(".tmp.npz")
    np.savez(tmp, keys=np.array([k.encode() for k in keys]), vectors=np.stack([cache[k] for k in keys]))
    tmp.replace(path)


class Embedder:
    """The product's local embedder (LocalEmbeddingProvider), with a cache of earlier vectors.

    FactStore.add_fact embeds one text per call. LongMemEval puts ~500 turns in each
    store, so the turns are encoded first, in length-sorted batches and in several
    processes, and saved under a key of the encoder code. The embed_fn that FactStore
    calls then answers from the cache. A batched vector equals the single-text vector
    to 1e-7 (padding is masked), so the product sees the vectors it would make itself.
    """

    def __init__(self, cache: dict[str, Any] | None = None) -> None:
        self._provider = LocalEmbeddingProvider(DEFAULT_MODEL_ID)
        self._cache: dict[str, Any] = cache if cache is not None else {}

    async def encode(self, texts: list[str]) -> list[list[float]]:
        response = await self._provider.embed(DEFAULT_MODEL_ID, EmbedRequest(texts=texts))
        return response.embeddings

    async def __call__(self, texts: list[str]) -> list[list[float]]:
        keys = [text_key(t) for t in texts]
        missing = [(k, t) for k, t in zip(keys, texts, strict=True) if k not in self._cache]
        if missing:
            vectors = await self.encode([t for _, t in missing])
            for (k, _), vec in zip(missing, vectors, strict=True):
                self._cache[k] = np.asarray(vec, dtype=np.float32)
        return [[float(v) for v in self._cache[k]] for k in keys]


_WORKER_EMBEDDER: Embedder | None = None


def _worker_init() -> None:
    global _WORKER_EMBEDDER
    _WORKER_EMBEDDER = Embedder(load_cache())
    # Load the model now, so the first timed recall does not pay for it.
    asyncio.run(_WORKER_EMBEDDER.encode(["warm up"]))


def _question_worker(q: dict[str, Any], work: str) -> dict[str, Any]:
    assert _WORKER_EMBEDDER is not None
    return asyncio.run(longmemeval_question(q, _WORKER_EMBEDDER, Path(work)))


async def fill_cache(texts: list[str]) -> int:
    """Encode every text not yet in the cache, in length-sorted batches. Returns how many were encoded.

    One process: on this Mac four encoder processes ran no faster than one (the
    matrix unit is shared), so the cache, not parallel work, is what saves time.
    """
    cache = load_cache()
    missing = sorted({t for t in texts if text_key(t) not in cache}, key=len)
    if not missing:
        return 0
    embed = Embedder()
    t0 = time.perf_counter()
    for start in range(0, len(missing), 32):
        chunk = missing[start : start + 32]
        for text, vec in zip(chunk, await embed.encode(chunk), strict=True):
            cache[text_key(text)] = np.asarray(vec, dtype=np.float32)
        done = start + len(chunk)
        if done % 2048 < 32 or done == len(missing):
            print(f"  embedded {done}/{len(missing)} new turns ({time.perf_counter() - t0:.0f}s)", flush=True)
            save_cache(cache)  # an interrupted first run keeps what it did
    return len(missing)


def quantile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return float(values[0])
    return statistics.quantiles(values, n=100, method="inclusive")[round(q * 100) - 1]


def rate(hits: int, total: int) -> float:
    return round(hits / total, 3) if total else 0.0


# ---------------------------------------------------------------- part 1


def load_sample(path: Path, size: int, seed: int) -> list[dict[str, Any]]:
    """A fixed-seed sample, balanced across question types; cached next to the results."""
    cache = DATA / f"longmemeval_sample_seed{seed}_n{size}.json"
    if cache.exists():
        return json.loads(cache.read_text())
    data = json.loads(path.read_text())
    # Abstention questions have no answer to find; a question with no evidence turn
    # cannot score a turn hit.
    pool = [
        q
        for q in data
        if not q["question_id"].endswith("_abs") and any(t.get("has_answer") for s in q["haystack_sessions"] for t in s)
    ]
    by_type: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for q in sorted(pool, key=lambda q: q["question_id"]):
        by_type[q["question_type"]].append(q)
    types = sorted(by_type)
    rng = random.Random(seed)
    sample: list[dict[str, Any]] = []
    for i, kind in enumerate(types):
        want = size // len(types) + (i < size % len(types))
        sample.extend(rng.sample(by_type[kind], min(want, len(by_type[kind]))))
    DATA.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(sample))
    return sample


async def longmemeval_question(q: dict[str, Any], embed: Embedder, work: Path) -> dict[str, Any]:
    # content -> the sessions it came from and whether any copy is an evidence turn
    turns: dict[str, dict[str, Any]] = {}
    order: list[tuple[str, bool]] = []
    empty = 0
    for sid, session in zip(q["haystack_session_ids"], q["haystack_sessions"], strict=True):
        for turn in session:
            text = (turn.get("content") or "").strip()
            if not text:
                empty += 1
                continue
            info = turns.setdefault(text, {"sessions": set(), "evidence": False})
            info["sessions"].add(sid)
            info["evidence"] |= bool(turn.get("has_answer"))
            order.append((text, bool(turn.get("has_answer"))))

    # A new dir for each question: north pools SQLite connections by path, so a
    # deleted and re-created file at the same path would still reach the old one.
    work.mkdir(parents=True)
    facts = FactStore(db_path=work / "facts.db", embed_fn=embed)
    gateway = LocalMemoryGateway(
        SQLiteContextStore(work / "memory.db"),
        facts,
        EpisodicStore(db_path=work / "episodic.db", embed_fn=embed),
    )
    reasons: collections.Counter[str] = collections.Counter()
    seen: set[str] = set()
    t0 = time.perf_counter()
    for text, _ in order:
        inserted = await facts.add_fact(text, "user")
        if inserted:
            seen.add(text)
            continue
        if text in seen:
            reasons["exact repeat of a turn already stored (no text lost)"] += 1
        elif _contains_secret(text):
            reasons["secret filter"] += 1
        elif _row_with(work / "facts.db", text):
            reasons["similarity >= 0.85 to a recent fact: overwrote that older fact"] += 1
            seen.add(text)
        else:
            reasons["normalized-text duplicate of a recent fact"] += 1
    add_seconds = time.perf_counter() - t0

    stored = _active_rows(work / "facts.db")
    kept = set(stored.values())
    turns_lost = sum(1 for text, _ in order if text not in kept)
    evidence_total = sum(1 for _, ev in order if ev)
    evidence_lost = sum(1 for text, ev in order if ev and text not in kept)

    principal = await gateway.principal_for("north", "general")
    answer_sessions = set(q["answer_session_ids"])
    t0 = time.perf_counter()
    recalled = await gateway.recall(principal, q["question"])
    ms = (time.perf_counter() - t0) * 1000
    got = [turns.get(stored.get(fid, ""), {"sessions": set(), "evidence": False}) for fid in recalled.fact_ids]
    if close_all_pools is not None:
        close_all_pools()
    shutil.rmtree(work, ignore_errors=True)
    return {
        "question_id": q["question_id"],
        "question_type": q["question_type"],
        "turns": len(order),
        "empty_turns": empty,
        "facts_stored": len(stored),
        "turns_lost": turns_lost,
        "evidence_turns": evidence_total,
        "evidence_turns_lost": evidence_lost,
        "evidence_kept": evidence_lost < evidence_total,
        "drop_reasons": dict(reasons),
        "facts_returned": len(recalled.fact_ids),
        "turn_hit": any(g["evidence"] for g in got),
        "session_hit": any(g["sessions"] & answer_sessions for g in got),
        "recall_ms": round(ms, 1),
        "add_seconds": round(add_seconds, 1),
    }


def _row_with(db: Path, text: str) -> bool:
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT 1 FROM context_facts WHERE content = ? LIMIT 1", (text,)).fetchone() is not None


def _active_rows(db: Path) -> dict[str, str]:
    with sqlite3.connect(db) as conn:
        return dict(conn.execute("SELECT id, content FROM context_facts WHERE status = 'active'").fetchall())


def summarize_longmemeval(rows: list[dict[str, Any]]) -> dict[str, Any]:
    def block(part: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(part)
        kept = [r for r in part if r["evidence_kept"]]
        return {
            "questions": n,
            "turn_hit_rate": rate(sum(r["turn_hit"] for r in part), n),
            # Only questions where FactStore kept at least one evidence turn: the search
            # part of the turn hit rate, apart from what the duplicate check removed.
            "questions_with_evidence_kept": len(kept),
            "turn_hit_rate_when_evidence_kept": rate(sum(r["turn_hit"] for r in kept), len(kept)),
            "session_hit_rate": rate(sum(r["session_hit"] for r in part), n),
            "facts_returned_mean": round(statistics.mean(r["facts_returned"] for r in part), 2) if n else 0,
            "facts_returned_median": statistics.median(r["facts_returned"] for r in part) if n else 0,
        }

    times = [r["recall_ms"] for r in rows]
    reasons: collections.Counter[str] = collections.Counter()
    for r in rows:
        reasons.update(r["drop_reasons"])
    by_type = collections.defaultdict(list)
    for r in rows:
        by_type[r["question_type"]].append(r)
    return {
        "overall": block(rows),
        "by_type": {kind: block(part) for kind, part in sorted(by_type.items())},
        "recall_ms_median": round(statistics.median(times), 1),
        "recall_ms_p95": round(quantile(times, 0.95), 1),
        "turns": sum(r["turns"] for r in rows),
        "empty_turns_skipped": sum(r["empty_turns"] for r in rows),
        "turns_lost": sum(r["turns_lost"] for r in rows),
        "evidence_turns": sum(r["evidence_turns"] for r in rows),
        "evidence_turns_lost": sum(r["evidence_turns_lost"] for r in rows),
        "questions_with_evidence_lost": sum(r["evidence_turns_lost"] > 0 for r in rows),
        "add_fact_false_by_reason": dict(reasons),
    }


def part_longmemeval(scratch: Path) -> dict[str, Any]:
    """One process per worker, each with its own FactStore per question; recall times are per call."""
    sample = load_sample(ARGS.longmemeval, ARGS.sample, ARGS.seed)
    texts = [(t.get("content") or "").strip() for q in sample for s in q["haystack_sessions"] for t in s]
    t0 = time.perf_counter()
    encoded = asyncio.run(fill_cache([t for t in texts if t]))
    embed_seconds = round(time.perf_counter() - t0)
    rows: list[dict[str, Any]] = []
    t0 = time.perf_counter()
    ctx = mp.get_context("spawn")
    with ProcessPoolExecutor(ARGS.workers, mp_context=ctx, initializer=_worker_init) as pool:
        futures = [pool.submit(_question_worker, q, str(scratch / f"lme_{i}")) for i, q in enumerate(sample)]
        for future in as_completed(futures):
            r = future.result()
            rows.append(r)
            print(
                f"  [{len(rows)}/{len(sample)}] {r['question_type']:<26} turn={int(r['turn_hit'])} "
                f"session={int(r['session_hit'])} facts={r['facts_returned']} lost={r['turns_lost']} "
                f"({time.perf_counter() - t0:.0f}s)",
                flush=True,
            )
    rows.sort(key=lambda r: r["question_id"])
    return {
        "seed": ARGS.seed,
        "workers": ARGS.workers,
        "turns_embedded_this_run": encoded,
        "embed_seconds": embed_seconds,
        "store_and_search_seconds": round(time.perf_counter() - t0),
        "summary": summarize_longmemeval(rows),
        "questions": rows,
    }


# ---------------------------------------------------------------- parts 2 and 3


def copy_db(src: Path, dst: Path) -> None:
    """Copy a SQLite file through the backup API, reading the source read-only."""
    with sqlite3.connect(f"file:{src}?mode=ro", uri=True) as source, sqlite3.connect(dst) as target:
        source.backup(target)


async def live_gateway(embed: Embedder, work: Path) -> tuple[LocalMemoryGateway, dict[str, str]]:
    for name in LIVE_DBS:
        if (ARGS.live / name).exists():
            copy_db(ARGS.live / name, work / name)
    facts = FactStore(db_path=work / "facts.db", embed_fn=embed)
    episodes = EpisodicStore(db_path=work / "episodic.db", embed_fn=embed)
    stores: list[Any] = [SQLiteContextStore(work / "memory.db"), facts, episodes]
    if MemoryUseStore is not None:
        stores.append(MemoryUseStore(work / "memory_use.db"))
    gateway = LocalMemoryGateway(*stores)
    with sqlite3.connect(work / "facts.db") as conn:
        texts = dict(conn.execute("SELECT id, content FROM context_facts").fetchall())
    return gateway, texts


async def part_user_questions(gateway: LocalMemoryGateway, texts: dict[str, str]) -> dict[str, Any]:
    path = DATA / "questions.json"
    if not path.exists():
        return {"skipped": f"{path} does not exist; run setup_data.py first"}
    questions = json.loads(path.read_text())
    principal = await gateway.principal_for("north", "general")
    facts_out, notes_out, times = [], [], []
    for item in questions["fact_questions"]:
        t0 = time.perf_counter()
        got = await gateway.recall(principal, item["question"])
        times.append((time.perf_counter() - t0) * 1000)
        shown = "\n".join(got.documents)
        in_facts = any(fid in got.fact_ids for fid in item["fact_ids"])
        in_profile = any(fid in texts and f"- {texts[fid]}" in shown for fid in item["fact_ids"])
        facts_out.append(
            {"question": item["question"], "in_facts": in_facts, "in_profile": in_profile, "given": len(got.fact_ids)}
        )
    for item in questions["note_questions"]:
        t0 = time.perf_counter()
        got = await gateway.recall(principal, item["question"])
        times.append((time.perf_counter() - t0) * 1000)
        notes_out.append({"question": item["question"], "hit": item["note_id"] in got.episode_ids})
    return {
        "summary": {
            "fact_questions": len(facts_out),
            "fact_found": sum(r["in_facts"] or r["in_profile"] for r in facts_out),
            "fact_in_recalled_facts": sum(r["in_facts"] for r in facts_out),
            "fact_only_in_profile": sum(r["in_profile"] and not r["in_facts"] for r in facts_out),
            "fact_missing": sum(not r["in_facts"] and not r["in_profile"] for r in facts_out),
            "facts_given_median": statistics.median(r["given"] for r in facts_out) if facts_out else 0,
            "note_questions": len(notes_out),
            "note_found": sum(r["hit"] for r in notes_out),
            "recall_ms_median": round(statistics.median(times), 1) if times else 0,
        },
        "fact_questions": facts_out,
        "note_questions": notes_out,
    }


async def part_memory_size(gateway: LocalMemoryGateway, work: Path) -> dict[str, Any]:
    src = ARGS.live / "tasks" / "tasks.db"
    if not src.exists():
        return {"skipped": f"{src} does not exist"}
    copy_db(src, work / "tasks.db")
    with sqlite3.connect(work / "tasks.db") as conn:
        prompts = [
            row[0]
            for row in conn.execute(
                "SELECT r.prompt FROM agent_runs r JOIN agent_run_events e ON e.run_id = r.run_id "
                "WHERE e.event = 'memory_recalled' AND r.started_at >= ? AND r.prompt IS NOT NULL "
                "GROUP BY r.run_id ORDER BY r.started_at",
                (ARGS.since,),
            )
        ]
    principal = await gateway.principal_for("north", "general")
    sizes, facts = [], []
    for prompt in prompts:
        got = await gateway.recall(principal, prompt)
        sizes.append(len(got.render()))
        facts.append(len(got.fact_ids))
    return {
        "since": ARGS.since,
        "runs": len(prompts),
        "distinct_prompts": len(set(prompts)),
        "render_chars_median": statistics.median(sizes) if sizes else 0,
        "render_chars_p90": round(quantile(sizes, 0.90)) if sizes else 0,
        "render_chars_max": max(sizes) if sizes else 0,
        "facts_given_median": statistics.median(facts) if facts else 0,
    }


async def part_live(embed: Embedder, scratch: Path) -> dict[str, Any]:
    if not (ARGS.live / "facts.db").exists():
        skipped = {"skipped": f"no live memory copy in {ARGS.live}"}
        return {"user_questions": skipped, "memory_size": skipped}
    work = scratch / "live"
    work.mkdir()
    gateway, texts = await live_gateway(embed, work)
    principal = await gateway.principal_for("north", "general")
    await gateway.recall(principal, "warm up")
    return {
        "user_questions": await part_user_questions(gateway, texts),
        "memory_size": await part_memory_size(gateway, work),
    }


# ---------------------------------------------------------------- report


def print_summary(report: dict[str, Any]) -> None:
    print(f"\n== memory check: {report['label']}  ({report['checkout']}, {report['git_head']})")
    lme = report.get("longmemeval")
    if lme:
        s = lme["summary"]
        o = s["overall"]
        print(
            f"1. LongMemEval ({o['questions']} questions): turn hit {o['turn_hit_rate']:.0%}, "
            f"session hit {o['session_hit_rate']:.0%}, facts returned mean {o['facts_returned_mean']}, "
            f"recall {s['recall_ms_median']} ms median / {s['recall_ms_p95']} ms p95"
        )
        print(
            f"   turn hit when an evidence turn was kept: {o['turn_hit_rate_when_evidence_kept']:.0%} "
            f"of {o['questions_with_evidence_kept']}"
        )
        for kind, b in s["by_type"].items():
            print(
                f"   {kind:<26} n={b['questions']:<3} turn {b['turn_hit_rate']:>4.0%}  "
                f"session {b['session_hit_rate']:>4.0%}  facts {b['facts_returned_mean']}  "
                f"turn|kept {b['turn_hit_rate_when_evidence_kept']:.0%} of {b['questions_with_evidence_kept']}"
            )
        print(
            f"   turns {s['turns']}, lost by FactStore {s['turns_lost']}, "
            f"evidence turns lost {s['evidence_turns_lost']}/{s['evidence_turns']}"
        )
        for reason, count in s["add_fact_false_by_reason"].items():
            print(f"     add_fact False: {count:>5}  {reason}")
        print(
            f"   embedding {lme['embed_seconds']} s ({lme['turns_embedded_this_run']} new turns), "
            f"store and search {lme['store_and_search_seconds']} s, {lme['workers']} workers"
        )
    live = report.get("live")
    if live:
        uq = live["user_questions"]
        if "summary" in uq:
            u = uq["summary"]
            print(
                f"2. User questions: facts found {u['fact_found']}/{u['fact_questions']} "
                f"(recalled {u['fact_in_recalled_facts']}, only in profile {u['fact_only_in_profile']}), "
                f"notes found {u['note_found']}/{u['note_questions']}"
            )
        else:
            print(f"2. User questions: {uq.get('skipped')}")
        ms = live["memory_size"]
        if "runs" in ms:
            print(
                f"3. Memory size ({ms['runs']} runs since {ms['since']}): render chars median "
                f"{ms['render_chars_median']}, p90 {ms['render_chars_p90']}"
            )
        else:
            print(f"3. Memory size: {ms.get('skipped')}")
    print(f"   took {report['seconds']} s; written to {report['written_to']}")


def git_head(repo: Path) -> str:
    try:
        git = ["git", "-C", str(repo), "rev-parse"]
        branch = subprocess.run([*git, "--abbrev-ref", "HEAD"], capture_output=True, text=True, check=True)
        sha = subprocess.run([*git, "--short=8", "HEAD"], capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return f"{branch.stdout.strip()}@{sha.stdout.strip()}"


def main() -> None:
    t0 = time.perf_counter()
    report: dict[str, Any] = {
        "label": ARGS.label,
        "checkout": str(REPO),
        "git_head": git_head(REPO),
        "memory_module": str(Path(memory.__file__).parent),
        "embedder": f"{DEFAULT_MODEL_ID} ({embedder_fingerprint()})",
    }
    with tempfile.TemporaryDirectory(prefix="memory_check_") as tmp:
        scratch = Path(tmp)
        if "longmemeval" not in ARGS.skip:
            report["longmemeval"] = part_longmemeval(scratch)
        if "live" not in ARGS.skip:
            report["live"] = asyncio.run(part_live(Embedder(), scratch))
    out = DATA / "results" / f"{ARGS.label}.json"
    report["seconds"] = round(time.perf_counter() - t0)
    report["written_to"] = str(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n")
    print_summary(report)


if __name__ == "__main__":
    main()
