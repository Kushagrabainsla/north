# memory

The `memory` package holds what north knows about the user and about past tasks. It stores facts, task episodes and the context documents, and it learns new facts from the ledger. `LocalMemoryGateway` is the one door to memory: every read and every write of facts, task notes and documents goes through it. In `architecture/modules.yaml` the package is the module `intelligence.memory`, in the `intelligence` layer.

## Main parts

| File | Key names | What it does |
|---|---|---|
| `base.py` | `ContextStore` (ABC), `MemoryGateway` (ABC) | The two interfaces. `ContextStore` reads, writes and deletes the context documents. `MemoryGateway` is the one door: it reads and writes all memory. |
| `models.py` | `ContextDocument`, `MemoryPrincipal`, `MemoryContext` | The document names (`user.md`, `judgement_rules.md`, `north_stars.md`, `soul.md`), the caller identity and the recall result. |
| `gateway.py` | `LocalMemoryGateway` | Recalls facts, episodes and the core card of the `user.md` profile for one principal. `search` gives the facts and notes of the same search, without the card. Scopes episodes by domain and facts by topic. Writes facts, notes and documents, and refreshes the profile after each fact or document write. Runs the fact upkeep (`maintain`, `date_facts`). |
| `documents.py` | `SQLiteContextStore` | Keeps the documents in `memory.db`. |
| `facts.py` | `FactStore` | One SQLite row per fact, each with its own embedding and an FTS5 word index (`context_facts_fts`). Adds, searches, supersedes, dates, merges and forgets facts. Recall merges a meaning ranking and a word ranking by rank (`utils/search.py`). |
| `memory_use.py` | `judge_later` | After a run ends, one background model call marks each recalled item used or not used. A use counts only when the judge quotes the answer or an action. The run gets a `memory_used` event. |
| `use_store.py` | `MemoryUseStore` | Counts loads and uses for each item in `memory_use.db`. `boosts` gives the small recall bonus for facts that tasks use. |
| `episodic.py` | `EpisodicStore` | One summary per ended task, with its outcome and an FTS5 word index (`episodes_fts`). Searched by meaning and by words, merged by rank, with a small recency weight and no near copies (MMR). A recalled note starts with its day in the Settings time zone ("Dec 4: ", with the year only for another year), then `[FAILED]`, `[CANCELLED]` or `[PARTIAL]` if the task did not succeed (`_label`). |
| `consolidator.py` | `EpisodeConsolidator` | The single writer of `episodic.db`. Reads ended tasks from the ledger and records one episode for each task. It skips a task in a temp folder, a failed task that had no model, and a task that called no tool when its note says "Next time: nothing new". "No tool" needs proof: each run of the task ended with an `agent_completed` row, and no row lists `tools_used`. A cancelled or failed run lists no tools, so its note stays. |
| `extraction.py` | `ExtractionPipeline`, `learning_status` | Reads the user's own messages from the ledger after a task ends. Writes facts, rules and goals. |
| `task_end_learning.py` | `TaskEndLearning` | When a task ends, writes the episodes, then starts skill learning. One run at a time. |
| `profile.py` | `rebuild_profile`, `core_card`, `move_rule_and_goal_facts` | Writes `user.md` from the facts and the rule and goal documents. Only the gateway calls it. `core_card` cuts the part that every task gets: the title, Identity, Preferences, User, North stars and Judgement rules. |
| `injection.py` | `ContextInjector` | Adds text, a file or a URL that the user gives to the context layer. |
| `backup.py` | `snapshot_memory` | Copies the memory databases into a time-stamped folder with the SQLite backup API. |
| `dedup.py` | `normalize_for_dedup` | Normalizes fact text to find facts that say the same thing. |
| `exceptions.py` | `ContextError`, `ContextReadError`, `ContextWriteError` | The package errors. |

## How north uses it

- `config/dependencies.py` builds `SQLiteContextStore`, `FactStore`, `EpisodicStore` and `LocalMemoryGateway`. It gives each store the shared `embed_fn`.
- `agents/base.py` calls `principal_for` and `recall` before an agent run, and `judge_later` after it. `agents/agentic_llm_agent.py` calls `read_persona`.
- `LocalMemoryGateway.recall` adds `0.1 x (use rate - 0.5)` from `MemoryUseStore.boosts` to each fact's cosine before the meaning list is ordered. A fact that was never loaded does not move.
- Fact recall returns up to `fact_limit` facts (default 10). A fact enters only if its cosine is 0.60 or more or it holds a word of the query, so a greeting gets no facts. An ended fact comes back with its "(true until ...)" label, a little below a current fact that matches as well. Without an embedding, the words alone answer. See docs/ARCHITECTURE.md Section 5.7.
- A principal that may read every topic also gets the core card of the profile (`core_card`), not all of `user.md`. In 47 judged tasks, the other topics were used one time. Recall drops a fact that the card shows as a line. A fact from another topic comes through the search when it matches.
- `approval/decider.py` recalls memory and reads `judgement_rules.md` to decide a card in autonomous mode.
- `orchestrator/north_star.py` reads `north_stars.md`. `orchestrator/coding_briefing.py` recalls facts for a coding task.
- `orchestrator/app.py` builds `ExtractionPipeline`, `EpisodeConsolidator`, `TaskEndLearning` and `ContextInjector`, and gives each one the gateway. At startup it calls `maintain` (`backfill_embeddings`, `deduplicate`, `date_facts`, `move_rule_and_goal_facts`, then the profile). The fact-upkeep flow calls `date_facts`.
- The `Orchestrator` calls `ExtractionPipeline.run_once` when a task ends. The hourly flow for task notes calls it too, for the answers you gave in a flow.
- `tools/universal/remember.py` and `tools/universal/forget.py` call `add_fact`, `matching_facts` and `forget_facts`. `tools/universal/search_memory.py` calls `search`. Every task starts with `search_memory`, so a task finds what the core card leaves out.
- `skills/distiller.py` reads successful notes with `successful_notes`.
- `web/api.py` reads and edits facts (`list_facts`, `add_fact`, `update_fact`, `delete_fact`) and lists notes (`recent_notes`). It calls `learning_status`. `orchestrator/api/context.py` reads, writes and deletes documents. `orchestrator/api/health.py` calls `check`.
- `bootstrap/onboarding.py` writes facts with `add_fact` and their provenance (`dates_checked=False`), then calls `refresh_profile`.
- The public interface is `__all__` in `__init__.py`. Only `config/dependencies.py` builds `FactStore` and `EpisodicStore`, from `memory.facts` and `memory.episodic`. The `__init__.py` docstring says that this prevents an import cycle.

## Data on disk

All files are in north's home (`~/.north` by default).

- `memory.db`: the context documents. `facts.db`: the facts. `episodic.db`: the episodes. `memory_use.db`: loads and uses for each recalled item.
- `extraction_watermark.txt` and `episode_watermark.txt`: how far each reader got in the ledger.
- `extraction_waiting.json`: the ids of your messages that north has read and not learned from yet.
- `backups/<stamp>/`: daily snapshots of `facts.db`, `episodic.db`, `memory.db`, `ledger.db` and `web.db`. The last 7 are kept.
- `context_archive/`: a copy of a document before the extraction pipeline shortens it.

## Rules

- Read and write memory only through `MemoryGateway`. Outside `memory/` and `config/dependencies.py`, do not call a store, import `FactStore` or `EpisodicStore` at run time, or call `rebuild_profile` (CODING_STYLE §7.3, "One layer per concern"). `tests/unit/architecture/test_memory_one_door.py` enforces this.
- Each fact or document write through the gateway refreshes `user.md` once. A note write does not, because notes are not in the profile.
- Learn facts about the user only from the user's own words: `PROMPT`, `MIC`, `MANUAL_INJECTION` and `CLARIFICATION` ledger rows. Agent output can be wrong, and north must not learn it as fact.
- Learn from a message only after its own task or flow run has ended. A message never waits for another task. If the user cancels a task, north learns nothing from it.
- A fact about the user lives in `FactStore`. A judgement rule or a goal lives in its document. `user.md` is a view of both, made by `rebuild_profile`. Do not keep a second copy.
- A fact is retired only by a newer fact with the same label (`about`), or as a duplicate. Do not let a model rewrite or retire stored facts: a wrong call destroys something that nothing puts back.
- Measure the meaning floor (`_MEANING_FLOOR` in `facts.py`) again when the embedding model changes. Absolute cosine values change with the model.
- Each store creates its own schema at construction with `CREATE TABLE IF NOT EXISTS` and guarded `ALTER TABLE` (CODING_STYLE §11.4). Use `utils.db.open_db_connection` (CODING_STYLE §11.1).
- Do blocking file and database work in a thread, with `asyncio.to_thread` (CODING_STYLE §10.3).
- A vector store stamps itself with the embedding model. When the model changes, the store clears or re-embeds its vectors (`utils/vector_space.py`).
- The tests for this package are in `tests/unit/context/` and `tests/unit/memory/`.
