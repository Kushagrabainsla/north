# Memory check

An automatic check of how well north's memory search finds the right memory.
Run it before and after each memory change, and compare the two result files.
It uses only the product code (`FactStore`, `LocalMemoryGateway.recall`) and changes nothing in it.

## Setup (one time)

The user's questions and the live memory copy are personal data.
They stay in `~/.north/experiments/memory_check/`, never in the repo.

```
.venv/bin/python experiments/memory_check/setup_data.py /path/to/recall_test.py --live /path/to/copy/of/north_home
```

- `recall_test.py` defines `FACT_QS` and `NOTE_QS`. The script is parsed, not run.
- `--live` is a copy of `~/.north` (not `~/.north` itself).
  The script copies `facts.db`, `episodic.db`, `memory.db`, `memory_use.db` and `tasks/tasks.db`.
- The LongMemEval data must be at `~/.north/experiments/longmemeval_s_cleaned.json` (or give `--longmemeval`).

## Run

```
.venv/bin/python experiments/memory_check/run.py --label main
.venv/bin/python experiments/memory_check/run.py --label my-branch /path/to/branch/checkout
```

The checkout argument selects the product code to measure. It defaults to the checkout that holds this file.
The result goes to `~/.north/experiments/memory_check/results/<label>.json`, and a summary is printed.

## What it measures

1. **LongMemEval search.** A fixed-seed sample of 60 questions (`--sample`, `--seed`), 10 for each question type.
   Abstention questions and questions with no evidence turn are left out.
   For each question, a fresh `FactStore` gets every non-empty haystack turn as a fact (category `user`).
   Then `recall()` runs with the `north`/`general` principal.
   - Turn hit: a returned fact is an evidence turn (`has_answer`).
   - Session hit: a returned fact comes from an answer session.
   - Facts returned, and recall milliseconds (median, p95).
   - Turns that `FactStore` drops or overwrites, with the reason, and the evidence turns lost.
     `turn_hit_rate_when_evidence_kept` shows the search apart from these losses.

   The check makes two measures and reports them side by side:
   - **As stored**: each turn goes through `FactStore.add_fact`, so the duplicate check applies.
   - **Search only**: each non-empty turn is its own fact, with no duplicate check.
     The rows go straight into `context_facts` with the cached vectors, with the columns that `FactStore` writes (status `active`, category `user`).
     Then `invalidate_cache()` runs, and the same `recall()` runs.
     If the checkout's `FactStore` keeps an FTS5 word index, triggers fill it during the inserts.
     If the store has a method that rebuilds a word index (a name such as `rebuild_word_index`), the check calls it after the inserts.
     If there are no triggers and no such method, the check runs the FTS5 `rebuild` command.
     The JSON records which of these happened (`word_index`).
2. **The user's questions** on a copy of the live memory.
   A fact question is found if an expected fact is in `fact_ids` or shown in the profile as `- <fact>`.
   A note question is found if the expected note is in `episode_ids`.
3. **Memory size.** For each run since 2026-11-28 (`--since`) with a `memory_recalled` event,
   `len(recall(prompt).render())`: median and p90.

## Time

The encoder is the slow part. More encoder processes do not make it faster on this Mac.
The turn vectors are cached in `~/.north/experiments/memory_check/embeddings/`, under a key of the model id and the encoder code.
The first run embeds 26,833 turns and takes about 25 minutes. After that, a run takes about 2 minutes.
A checkout that changes the encoder gets a new cache, and its first run is slow again.
The store and search steps run in `--workers` processes (default 4).
The results are the same from run to run.
