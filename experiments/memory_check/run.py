"""Memory check: how well north's memory search finds the right memory.

Run it before and after each memory change, on the same data:

    .venv/bin/python experiments/memory_check/run.py --label main [checkout]

The checkout defaults to the one that holds this file. Give another checkout (for
example a branch worktree) to measure its product code with this same check.

Three parts, all through the product code (FactStore, LocalMemoryGateway.recall):

1. LongMemEval search. A fixed-seed sample of questions from the public benchmark,
   balanced across question types. For each question, a fresh FactStore holds every
   haystack turn as one fact. recall() must return an evidence turn (turn hit) or a
   turn from an answer session (session hit). Two measures: "as stored" adds the
   turns through FactStore.add_fact (its duplicate check applies); "search only"
   inserts every turn as its own row, so it shows the search alone.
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
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import UTC, datetime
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
from utils.db import open_db_connection  # noqa: E402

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


def _turns_of(q: dict[str, Any]) -> tuple[list[tuple[str, str, bool]], int]:
    """(text, session id, is evidence) for each non-empty turn, and how many turns were empty."""
    order: list[tuple[str, str, bool]] = []
    empty = 0
    for sid, session in zip(q["haystack_session_ids"], q["haystack_sessions"], strict=True):
        for turn in session:
            text = (turn.get("content") or "").strip()
            if not text:
                empty += 1
                continue
            order.append((text, sid, bool(turn.get("has_answer"))))
    return order, empty


def _new_gateway(work: Path, embed: Embedder) -> tuple[FactStore, LocalMemoryGateway]:
    # A new dir for each store: north pools SQLite connections by path, so a
    # deleted and re-created file at the same path would still reach the old one.
    work.mkdir(parents=True)
    facts = FactStore(db_path=work / "facts.db", embed_fn=embed)
    gateway = LocalMemoryGateway(
        SQLiteContextStore(work / "memory.db"),
        facts,
        EpisodicStore(db_path=work / "episodic.db", embed_fn=embed),
    )
    return facts, gateway


async def _search(
    gateway: LocalMemoryGateway, q: dict[str, Any], rows: dict[str, list[tuple[str, bool]]]
) -> dict[str, Any]:
    """One recall for the question; *rows* maps a fact id to the (session, is evidence) turns it holds."""
    principal = await gateway.principal_for("north", "general")
    t0 = time.perf_counter()
    recalled = await gateway.recall(principal, q["question"])
    ms = (time.perf_counter() - t0) * 1000
    got = [turn for fid in recalled.fact_ids for turn in rows.get(fid, [])]
    answer_sessions = set(q["answer_session_ids"])
    return {
        "facts_returned": len(recalled.fact_ids),
        "turn_hit": any(ev for _, ev in got),
        "session_hit": any(sid in answer_sessions for sid, _ in got),
        "recall_ms": round(ms, 1),
    }


async def as_stored(q: dict[str, Any], embed: Embedder, work: Path) -> dict[str, Any]:
    """Every turn through FactStore.add_fact, as north stores a fact: the duplicate check applies."""
    order, empty = _turns_of(q)
    facts, gateway = _new_gateway(work, embed)
    reasons: collections.Counter[str] = collections.Counter()
    seen: set[str] = set()
    t0 = time.perf_counter()
    for text, _, _ in order:
        if await facts.add_fact(text, "user"):
            seen.add(text)
        elif text in seen:
            reasons["exact repeat of a turn already stored (no text lost)"] += 1
        elif _contains_secret(text):
            reasons["secret filter"] += 1
        elif _row_with(work / "facts.db", text):
            reasons["similarity >= 0.85 to a recent fact: overwrote that older fact"] += 1
            seen.add(text)
        else:
            reasons["normalized-text duplicate of a recent fact"] += 1
    store_seconds = time.perf_counter() - t0

    stored = _active_rows(work / "facts.db")
    kept = set(stored.values())
    by_text: dict[str, list[tuple[str, bool]]] = collections.defaultdict(list)
    for text, sid, ev in order:
        by_text[text].append((sid, ev))
    evidence_total = sum(ev for _, _, ev in order)
    evidence_lost = sum(1 for text, _, ev in order if ev and text not in kept)
    result = await _search(gateway, q, {fid: by_text.get(text, []) for fid, text in stored.items()})
    return {
        **result,
        "turns": len(order),
        "empty_turns": empty,
        "facts_stored": len(stored),
        "turns_lost": sum(1 for text, _, _ in order if text not in kept),
        "evidence_turns": evidence_total,
        "evidence_turns_lost": evidence_lost,
        "evidence_kept": evidence_lost < evidence_total,
        "drop_reasons": dict(reasons),
        "store_seconds": round(store_seconds, 1),
    }


_INDEX_METHOD = re.compile(
    r"(rebuild|backfill|reindex|refresh|sync).*(index|fts|word|keyword|text|search)|(index|fts).*(rebuild|backfill)",
    re.IGNORECASE,
)


def _index_method(facts: FactStore) -> str | None:
    """A FactStore method that rebuilds a word index and needs no arguments: public names first."""
    names = sorted(
        (n for n in dir(type(facts)) if _INDEX_METHOD.search(n) and "embed" not in n.lower()),
        key=lambda n: (n.startswith("_"), n),
    )
    for name in names:
        method = getattr(facts, name)
        if not callable(method):
            continue
        params = inspect.signature(method).parameters.values()
        if all(p.default is not inspect.Parameter.empty or p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD) for p in params):
            return name
    return None


def _word_index(db: Path) -> tuple[list[str], list[str]]:
    """FTS5 tables in the store and the triggers on context_facts."""
    with sqlite3.connect(db) as conn:
        fts = [
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND sql LIKE '%USING fts5%'")
        ]
        triggers = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'context_facts'"
            )
        ]
    return fts, triggers


async def _fill_word_index(facts: FactStore, db: Path) -> str:
    """Make a word index, if the checkout's FactStore keeps one, cover the rows inserted directly.

    Triggers on context_facts fill it during the inserts. A store method that rebuilds
    the index is then called too. With neither, an external-content FTS5 table gets its
    own 'rebuild' command.
    """
    fts, triggers = _word_index(db)
    name = _index_method(facts)
    if name is not None:
        result = getattr(facts, name)()
        if inspect.isawaitable(result):
            await result
        return f"FactStore.{name}() called" + (f"; triggers {', '.join(triggers)}" if triggers else "")
    if not fts:
        return "no word index"
    if triggers:
        return f"filled by triggers {', '.join(triggers)}"
    with sqlite3.connect(db) as conn:
        for table in fts:
            conn.execute(f"INSERT INTO {table}({table}) VALUES('rebuild')")  # noqa: S608 - names from sqlite_master
    return f"FTS5 'rebuild' run on {', '.join(fts)}"


def _insert_rows(db: Path, rows: list[tuple[str, str, list[float]]]) -> None:
    """Insert (id, text, vector) rows as FactStore writes a new user fact, through north's own connection."""
    now = datetime.now(UTC).isoformat()
    values = {
        "category": "user",
        "updated_at": now,
        "subject": "user",
        "confidence": 0.8,
        "status": "active",
        "observed_at": now,
        "dates_checked": 1,
        "confirmed": 1,
    }
    with open_db_connection(db) as conn:
        columns = [r[1] for r in conn.execute("PRAGMA table_info(context_facts)")]
        names = ["id", "content", "embedding", *(c for c in values if c in columns)]
        sql = f"INSERT INTO context_facts ({', '.join(names)}) VALUES ({', '.join('?' for _ in names)})"  # noqa: S608
        extra = [values[c] for c in names[3:]]
        conn.executemany(sql, [(fid, text, json.dumps(vec), *extra) for fid, text, vec in rows])


async def search_only(q: dict[str, Any], embed: Embedder, work: Path) -> dict[str, Any]:
    """Every non-empty turn as its own fact, with no duplicate check: what the search finds on its own."""
    order, _ = _turns_of(q)
    facts, gateway = _new_gateway(work, embed)
    vectors = await embed([text for text, _, _ in order])
    ids = [uuid.uuid4().hex for _ in order]
    t0 = time.perf_counter()
    _insert_rows(
        work / "facts.db", [(fid, text, vec) for fid, (text, _, _), vec in zip(ids, order, vectors, strict=True)]
    )
    word_index = await _fill_word_index(facts, work / "facts.db")
    # A store with an in-memory fact cache must reread the table; one that reads the database has none.
    if hasattr(facts, "invalidate_cache"):
        facts.invalidate_cache()
    store_seconds = time.perf_counter() - t0
    fts, _ = _word_index(work / "facts.db")
    with sqlite3.connect(work / "facts.db") as conn:
        stored = conn.execute("SELECT COUNT(*) FROM context_facts WHERE status = 'active'").fetchone()[0]
        indexed = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in fts}  # noqa: S608
    result = await _search(gateway, q, {fid: [(sid, ev)] for fid, (_, sid, ev) in zip(ids, order, strict=True)})
    return {
        **result,
        "facts_stored": stored,
        "word_index": word_index,
        "word_index_rows": indexed,
        "store_seconds": round(store_seconds, 2),
    }


async def longmemeval_question(q: dict[str, Any], embed: Embedder, work: Path) -> dict[str, Any]:
    row = {"question_id": q["question_id"], "question_type": q["question_type"]}
    row["as_stored"] = await as_stored(q, embed, work / "as_stored")
    row["search_only"] = await search_only(q, embed, work / "search_only")
    if close_all_pools is not None:
        close_all_pools()
    shutil.rmtree(work, ignore_errors=True)
    return row


def _row_with(db: Path, text: str) -> bool:
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT 1 FROM context_facts WHERE content = ? LIMIT 1", (text,)).fetchone() is not None


def _active_rows(db: Path) -> dict[str, str]:
    with sqlite3.connect(db) as conn:
        return dict(conn.execute("SELECT id, content FROM context_facts WHERE status = 'active'").fetchall())


def _block(part: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(part)
    out = {
        "questions": n,
        "turn_hit_rate": rate(sum(r["turn_hit"] for r in part), n),
        "session_hit_rate": rate(sum(r["session_hit"] for r in part), n),
        "facts_returned_mean": round(statistics.mean(r["facts_returned"] for r in part), 2) if n else 0,
        "facts_returned_median": statistics.median(r["facts_returned"] for r in part) if n else 0,
    }
    if part and "evidence_kept" in part[0]:
        # Only questions where FactStore kept at least one evidence turn.
        kept = [r for r in part if r["evidence_kept"]]
        out["questions_with_evidence_kept"] = len(kept)
        out["turn_hit_rate_when_evidence_kept"] = rate(sum(r["turn_hit"] for r in kept), len(kept))
    return out


def _measure(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
    part = [r[key] for r in rows]
    by_type: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for r in rows:
        by_type[r["question_type"]].append(r[key])
    times = [p["recall_ms"] for p in part]
    return {
        "overall": _block(part),
        "by_type": {kind: _block(p) for kind, p in sorted(by_type.items())},
        "recall_ms_median": round(statistics.median(times), 1),
        "recall_ms_p95": round(quantile(times, 0.95), 1),
        "store_seconds_median": round(statistics.median(p["store_seconds"] for p in part), 2),
    }


def summarize_longmemeval(rows: list[dict[str, Any]]) -> dict[str, Any]:
    stored = [r["as_stored"] for r in rows]
    reasons: collections.Counter[str] = collections.Counter()
    for s in stored:
        reasons.update(s["drop_reasons"])
    return {
        "as_stored": {
            **_measure(rows, "as_stored"),
            "turns": sum(s["turns"] for s in stored),
            "empty_turns_skipped": sum(s["empty_turns"] for s in stored),
            "turns_lost": sum(s["turns_lost"] for s in stored),
            "evidence_turns": sum(s["evidence_turns"] for s in stored),
            "evidence_turns_lost": sum(s["evidence_turns_lost"] for s in stored),
            "questions_with_evidence_lost": sum(s["evidence_turns_lost"] > 0 for s in stored),
            "add_fact_false_by_reason": dict(reasons),
        },
        "search_only": {
            **_measure(rows, "search_only"),
            "facts_stored": sum(r["search_only"]["facts_stored"] for r in rows),
            "word_index": sorted({r["search_only"]["word_index"] for r in rows}),
        },
    }


def part_longmemeval(scratch: Path) -> dict[str, Any]:
    """One process per worker, each with its own FactStores per question; recall times are per call."""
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
            a, s = r["as_stored"], r["search_only"]
            print(
                f"  [{len(rows)}/{len(sample)}] {r['question_type']:<26} as stored: turn={int(a['turn_hit'])} "
                f"session={int(a['session_hit'])} facts={a['facts_returned']} lost={a['turns_lost']} | "
                f"search only: turn={int(s['turn_hit'])} session={int(s['session_hit'])} facts={s['facts_returned']} "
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
        a, s = lme["summary"]["as_stored"], lme["summary"]["search_only"]
        ao, so = a["overall"], s["overall"]
        print(f"1. LongMemEval ({ao['questions']} questions)          as stored | search only")
        print(f"   turn hit                             {ao['turn_hit_rate']:>8.0%} | {so['turn_hit_rate']:>6.0%}")
        print(
            f"   session hit                          {ao['session_hit_rate']:>8.0%} | {so['session_hit_rate']:>6.0%}"
        )
        print(
            f"   facts returned (mean)                {ao['facts_returned_mean']:>8} | {so['facts_returned_mean']:>6}"
        )
        print(f"   recall ms (median)                   {a['recall_ms_median']:>8} | {s['recall_ms_median']:>6}")
        print(f"   recall ms (p95)                      {a['recall_ms_p95']:>8} | {s['recall_ms_p95']:>6}")
        print(
            f"   store seconds per question (median)  {a['store_seconds_median']:>8} | {s['store_seconds_median']:>6}"
        )
        print("   by type: turn / session hit, facts   as stored        | search only")
        for kind, b in a["by_type"].items():
            c = s["by_type"][kind]
            print(
                f"   {kind:<26} n={b['questions']:<3} {b['turn_hit_rate']:>4.0%} / {b['session_hit_rate']:>4.0%}, "
                f"{b['facts_returned_mean']:>4} | {c['turn_hit_rate']:>4.0%} / {c['session_hit_rate']:>4.0%}, "
                f"{c['facts_returned_mean']:>4}"
            )
        print(
            f"   as stored: turn hit {ao['turn_hit_rate_when_evidence_kept']:.0%} on the "
            f"{ao['questions_with_evidence_kept']} questions that kept an evidence turn"
        )
        print(
            f"   as stored: turns {a['turns']}, lost by FactStore {a['turns_lost']}, "
            f"evidence turns lost {a['evidence_turns_lost']}/{a['evidence_turns']}"
        )
        for reason, count in a["add_fact_false_by_reason"].items():
            print(f"     add_fact False: {count:>5}  {reason}")
        print(f"   search only: {s['facts_stored']} facts stored; word index: {'; '.join(s['word_index'])}")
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
