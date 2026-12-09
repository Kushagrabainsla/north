# north: System Specification
### Personal Life Operating System
> The running version lives in `pyproject.toml`; see `CHANGELOG.md` for release history.

---

## Table of Contents

1. [Vision](#1-vision)
2. [System Overview](#2-system-overview)
3. [Perception Layer](#3-perception-layer)
4. [The Ledger](#4-the-ledger)
5. [Context Layer](#5-context-layer)
6. [The Orchestrator](#6-the-orchestrator)
7. [Agent Layer](#7-agent-layer)
8. [Inference Router](#8-inference-router)
9. [Approval Layer](#9-approval-layer)
10. [Interface Model](#10-interface-model)
11. [Cron and Async Jobs](#11-cron-and-async-jobs)
12. [Storage Model](#12-storage-model)
13. [End-to-End Data Flow](#13-end-to-end-data-flow)
14. [Repository Structure](#14-repository-structure)
15. [Open Questions](#15-open-questions)
16. [Tech Stack](#16-tech-stack)

> **See also:** [docs/TECHNICAL_FEATURES.md](TECHNICAL_FEATURES.md) - deep-dives on the twelve most interesting engineering decisions (ReAct loop, dynamic pool tiering, EMA scoring, context compaction, SLSA attestation, etc.)

> **What changed in 1.3:** asyncio.Event-based approval waiting (§9), JSON mode for all structured-output callers (§8.2), native function calling + token streaming in the ReAct loop (§7.6, §8.7), EMA confidence scoring (§7.5), semantic context search via OpenRouter embeddings (§5.7), episodic memory layer (§5.8), webhook event ingestion (§4.3, §6.8, §11.5), and two new SQLite stores (`embeddings.db`, `episodic.db`, §12.1).
>
> **What changed since 1.3:** curl installer (`scripts/install.sh`), GHCR image publishing via GitHub Actions, bundled `cli/docker-compose.yml` so install works without cloning the repo, `$HOME` workspace mount in Docker, workspace auto-detection from CWD in `north task` / `north chat`, `~/.north/.env` as the canonical config location, and fixed `north tasks` returning stale historical entries (§6).
>
> **What changed (modular refactor + inference hardening):** extracted `agents/constants.py`, `agents/schemas.py`, `agents/context_compaction.py`, `inference/constants.py`, and `orchestrator/constants.py` - no module-level code lives inline in its parent module anymore; `duration_ms` and `error_type` columns added to `LedgerEntry` with idempotent SQLite migration (§4.2); `classify_error()` in `failure_handler.py` maps any exception to a stable string tag written to `error_type` (§6.7); CI split into parallel `lint` and `test` jobs with `astral-sh/setup-uv` caching and per-job `timeout-minutes`; Docker workflow updated to multi-platform (`linux/amd64`, `linux/arm64`), GHA layer cache, BuildKit SBOM + provenance, and SLSA attestation via `actions/attest@v4`.
>
> **What changed (1.3.3 - multi-provider inference):** replaced `OpenRouterInferenceRouter` with `ModelDispatcher` (multi-provider), added `GroqRouter` and `GeminiRouter`, introduced `ModelCapability`/`ModelInfo`/`Provider` protocol, per-model EMA confidence tracking (`inference/dispatcher.py`), `ContextTooLargeError` caught and compacted in `AgenticLLMAgent`.

---

## 1. Vision

Most of what we call work in daily life is not real thinking. It is coordination overhead. Planning a week, tracking finances, managing academic deadlines, preparing for an internship: none of this requires you specifically. It just requires context about you.

north is a personal AI operating system that runs continuously in the background. You give it a north star (what you want to achieve, who you want to become) and it handles the operational work across every domain of your life. You review, approve, and enjoy the output. The cognitive load of coordination disappears.

**Core principle:** You should spend your time thinking, deciding, and experiencing, not managing. north manages so you do not have to.

---

## 2. System Overview

north is built from six distinct layers - Perception, Orchestrator, Agent, Approval, plus the shared Ledger and Context layers. Each has one clear job. Together they form a pipeline from raw input to real-world execution on your behalf.

```
+-----------------------------------------------------+
|                        YOU                          |
|          Voice (dictation key) · Text prompt        |
+------------------------+----------------------------+
                         |
+------------------------v----------------------------+
|                 PERCEPTION LAYER                    |
|          Dictation key (Whisper) · Keyboard input   |
+------------------------+----------------------------+
                         |
                         | direct routing (not through Ledger)
                         |
+------------------------v----------------------------+
|                   ORCHESTRATOR                      |
|     Plan (classify + plan) -> North star -> Route   |
+-------+------------------+------------------+-------+
        |                  |                  |
+-------v------+  +--------v-----+  +---------v----+  +---------+
|   Wellness   |  |     Home     |  |     News     |  | General |
+--------------+  +--------------+  +--------------+  +---------+
        |                  |                  |              |
        +------------------+------------------+--------------+
                           |
                  Task Context Object (SQLite)
                           |
+------------------------v----------------------------+
|                  APPROVAL LAYER                     |
|      macOS notifications · Three card types         |
+------------------------+----------------------------+
                         |
+------------------------v----------------------------+
|               REAL-WORLD EXECUTION                  |
+-----------------------------------------------------+
         ^ feedback loop back into context layer

+-----------------------------------------------------+
|                    THE LEDGER                       |
|   Every layer writes events here asynchronously     |
|   Append-only · SQLite · Never blocks the main path |
+-----------------------------------------------------+

+-----------------------------------------------------+
|                  CONTEXT LAYER                      |
|   Built by extraction pipeline reading the Ledger   |
|   public · private · privacy rules ·                |
|   judgement rules · north stars                     |
+-----------------------------------------------------+
```

**Critical data flow note:** Input goes directly from the Perception Layer to the Orchestrator. The Ledger is not in the request path. Every layer writes to the Ledger asynchronously as a side effect. The Ledger feeds the Context Layer via the extraction pipeline, which runs as a background job. The Orchestrator reads from the Context Layer at the start of each task, not from the Ledger directly.

### 2.1 Capability entities: tool, skill, flow, policy, agent, schedule

north extends itself through a small hierarchy. Choosing the right entity is the core design decision, so the boundaries are fixed:

| Primitive | What it is | Authority | Activation | Cost | Use when |
|---|---|---|---|---|---|
| **Tool** | Deterministic code the model calls (`write_file`, `git`, `web_search`) | n/a (it just runs) | The model decides to call it | one function call | the work is deterministic - never make a model do what code can do reliably |
| **Skill** | Reusable procedural knowledge (a `SKILL.md`) that can own an executor and several atomic tools | advisory in ordinary tasks; server-enforced execution contract when selected by a flow | chosen by the task model from the list of every skill's name and description, or explicitly by a flow step | one `use_skill` call when a task loads it; one agent run when invoked by a flow | there is a known-good procedure for a class of work ("how to debug a flaky test") |
| **Flow** | An ordered sequence of skill invocations with inputs and approval boundaries | coordinates skills; never calls tools directly | explicitly run or triggered by a schedule after evidence-backed activation | one agent run per skill step | several reusable procedures must complete in a controlled order |
| **Policy** | An authoritative *rule* (a `resources/policies/*.md`) | binding - overrides task/skill/user on conflict | deterministic, by agent name (`applies_to`), injected high (system prompt), always on | no extra model call | a cross-cutting rule must *always* hold (safety guardrails, clean-code) |
| **Agent** | north itself: the one model loop every task runs in | its system prompt | always north | the task's model calls | there is one; a specialism is a skill, and coding goes to the installed coding agents |
| **Schedule** | A durable time trigger for an active flow, skill, or task | starts work but does not define its procedure | one-shot, interval, wall-clock, or cron timing | no model cost until it fires | known work should begin later or recur |

The execution hierarchy is **flow -> skill -> tool**. A flow stores no executor or tool choice. An executable skill declares its agent, exact tool allowlist, input/output object schemas, minimum approval, and success criteria; the runner resolves all of them through the skill fingerprint. Skills teach; policies bind. Flow approval modes are server-enforced at the tool boundary, so a read-only skill step cannot mutate merely because its prose was misunderstood. A policy is only as strong as the model that reads it, so critical policies are also backed by deterministic enforcement (approval-gated mutating tools, the Definition-of-Done gate) - see `resources/policies/` and `agents/policy.py`.

User-defined workflows are authored from prompts through `create_skill` and `create_flow` as learned runtime documents, not new built-ins or repository code. Creating, updating or activating a skill, flow or tool is one approval that covers its test and switching it on: a skill is checked before anything is written (a `Use when` description, format and size, contract tools that exist, and no near-copy of another skill of its domains; there is no selection test, because a task chooses a skill by reading every skill's name and description), a tool is called once with `test_params` through the approval layer (so what that call does still asks), and a flow is run once in test mode with each step asking as usual. Only a version that passes goes live; a failing new one stays a draft and a failing edit leaves the live version in place. Draft skills may be invoked by exact name in test-mode flows under their usual approval and tool boundaries; they remain excluded from the skill list of ordinary tasks, execution-mode flows, and schedules. A live flow still needs live dependencies and evidence for the exact definition. Missing or wrongly typed resolved inputs pause before step approval or agent work. The dashboard run API also accepts runtime `inputs`.

Prompt-based authoring gathers missing outcome, input/preferences, output/delivery, workload, safety, and timing choices before creating the candidate. Timing must be explicitly manual-only, one-time, or recurring, with complete date/time or interval details. Timezone is never an intake question or flow input: it comes only from the user's North settings via trusted runtime context. Schedule tools and creation/update APIs do not accept timezone overrides. Recurring schedules use the current settings timezone for display and firing calculations, including after a settings change, and a change does not count the slots before it as missed. One-time local date/time is resolved to an absolute instant when scheduled, using settings, and is not moved by a later timezone change. Deferring activation does not imply manual-only use. Existing cadence and local clock time are preserved on updates unless the user changes them. This is conversational intake through `ask_user`, not a new scheduling engine or a `FLOW.yaml` schedule field: schedules remain separate records installed through `create_flow` action `schedule` only after testing and confirmation. Setup summaries distinguish chosen timing pending installation from an installed schedule verified by read-back.

Updating an existing user-authored `SKILL.md` or `FLOW.yaml` requires fresh human approval bound to the proposed parameters, resolved path, and previous content hash. North snapshots the previous version, and the update goes live only if it passes its test. This journal entry grants no ownership or future autonomous rewrite authority. Source-edit policies do not opt into this exception; protected paths and root/symlink checks remain enforced.

---

## 3. Perception Layer

The Perception Layer is how north receives input. In v1, all input is explicit and user-initiated. Nothing is captured passively or ambiently.

### 3.1 Voice Input: Dictation Key

A configurable push-to-talk hotkey triggers audio capture. The user speaks, releases the key, and the captured audio is sent to OpenRouter's transcription endpoint (`POST /api/v1/audio/transcriptions`) using the same `NORTH_OPENROUTER_API_KEY` north already uses for LLM inference. The transcribed text is then routed to the Orchestrator via `POST /orchestrator/task`.

- Cloud transcription via OpenRouter (Section 8), one provider and one API key for both LLM and STT
- No wake word, no ambient capture, no continuous mic
- Every transcription is intentional and user-initiated
- Transcribed text is treated identically to keyboard input downstream
- The capture hotkey is configurable and intentionally **not** `Fn`, which is reserved for macOS's built-in Dictation. Default: `Right Option + Space` (configurable in `~/.north/settings.toml`).

The trade-off is explicit: audio leaves the machine in exchange for sub-second transcription latency. The `Notifier`-style pattern (`docs/CODING_STYLE.md` Section 6.1) keeps a future local fallback (e.g. `mlx-whisper`) cheap to add if local-first ever becomes a requirement again.

### 3.2 Text Input: Keyboard Prompt

The user types a prompt directly into the CLI or the interactive TUI and submits it. Routes directly to the Orchestrator via the same endpoint.

- Available via CLI: `north task "your prompt here"`
- Available via the interactive TUI: `north chat`
- Both paths hit `POST /orchestrator/task`

### 3.3 What Is Out of Scope for v1

- Screen capture
- Ambient microphone recording
- Browser extension and DOM parsing
- Mobile microphone input
- Wake word detection
- Native app integrations (Gmail, Canvas, etc.)

These are deliberately deferred. v1 perception is intentional input only.

---

## 4. The Ledger

The Ledger is the system's complete, permanent audit trail. Every event that happens in north (whether triggered by the user, a cron job, an async job, or an agent) writes an entry to the Ledger asynchronously. The Ledger write never blocks the main request path. Nothing is deleted by default.

### 4.1 Purpose

The Ledger serves three jobs simultaneously:

1. **Audit trail:** complete history of everything north did and why
2. **Failure recovery:** granular per-agent entries with full structured output allow partial task reconstruction without wasting tokens
3. **Context source:** the extraction pipeline reads the Ledger to build and update the Context Layer

### 4.2 Schema

```sql
CREATE TABLE ledger (
  id              TEXT PRIMARY KEY,
  timestamp       DATETIME NOT NULL,
  source          TEXT NOT NULL,
    -- full enum defined in Section 4.3
  task_id         TEXT,              -- links to a task if part of one
  agent           TEXT,              -- which agent wrote this entry (if applicable)
  input           TEXT,              -- what triggered this event
  action          TEXT,              -- what the system did
  output          TEXT,              -- human-readable summarized result for UI display
  agent_output    JSON,              -- full structured agent output for Task Context reconstruction on failure
  tools_used      JSON,              -- list of tools called during this event
  model_used      TEXT,              -- which LLM was used
  tokens_in       INTEGER,
  tokens_out      INTEGER,
  cost_usd        REAL,
  duration_ms     INTEGER,           -- wall-clock duration of the event in milliseconds
  error_type      TEXT,              -- stable tag from classify_error(): rate_limit | context_overflow | timeout | network | parse_error | config_error | logic_error
  status          TEXT,              -- completed | pending | failed | approved | rejected | cancelled | awaiting_input
  created_at      DATETIME DEFAULT CURRENT_TIMESTAMP
)
```

**Two output fields are intentional.** `output` is a human-readable summary shown in the CLI and TUI ledger views. `agent_output` is the full structured JSON the agent produced, used exclusively for reconstructing the Task Context Object during failure recovery. Both are written together when an agent completes its subtask.

### 4.3 Source Field: Complete Enum

The `source` field must be exactly one of the following values. All writers across the entire codebase must use these exact strings. No other values are valid.

```
prompt              user typed a prompt via CLI or TUI
mic                 user spoke via dictation key, Whisper transcribed
cron                job triggered by the cron scheduler
agent               an agent writing its own completion entry
async               an async or retry job triggered by the job processor
system              internal system events (startup, shutdown, config change,
                    planning and routing decisions, north star checks,
                    extraction pipeline writes, tool confidence updates)
manual_injection    user fed context via file, text, or URL
inference_router    inference cost and model usage logging per API call
approval            user approved, rejected, or answered a question card
clarification       the user's answer to an ask_user question (learnable)
webhook             task triggered by an external service via POST /orchestrator/webhooks/{source}
flow                a flow run that is a task of its own: its name and how it ended, and
                    a step that failed its checks and runs again
                    (orchestrator/flow_tasks.py); task notes and learning ignore it
```

### 4.4 Write Rules

- Every agent writes its own entry immediately upon completing its subtask, not when the whole task completes
- The Orchestrator writes entries (source: system) for planning decisions, routing decisions, and north star checks
- The Orchestrator writes entries (source: system) for every inter-agent data request it mediates
- The job processor writes entries for every cron and async job execution
- The Approval Layer writes entries (source: approval) for every approval, rejection, and question answered
- The Inference Router writes entries (source: inference_router) for every inference call
- Entries are never modified after writing, only new entries are added
- All Ledger writes are asynchronous and non-blocking

### 4.5 Granularity

One entry per agent per task, not one entry per task. This is critical for failure recovery. If three agents are running and one fails, the two completed agents' full outputs are preserved in `agent_output` in the Ledger and can be reconstructed into a partial Task Context Object without re-running them.

---

## 5. Context Layer

The Context Layer is a structured, persistent model of the user: goals, preferences, constraints, decision patterns, and north stars. Every agent reads from it. It starts empty and grows naturally from usage. No onboarding, no structured intake.

### 5.1 Storage

Four documents, kept in SQLite (`~/.north/memory.db`) by `SQLiteContextStore`. The Memory page shows and edits them.

```
user.md              <- who you are. a view built from your facts and the two documents below.
judgement_rules.md   <- how you decide. confidence-scored. self-updating.
north_stars.md       <- what you are working toward, across all time horizons.
soul.md              <- north's own persona: voice, values, sense of humour.
```

Facts live in `~/.north/facts.db` (`FactStore`) and task notes in `~/.north/episodic.db` (`EpisodicStore`).

### 5.2 One Door: the MemoryGateway

Memory has one door: `MemoryGateway` (defined in `memory/base.py`, implemented by `LocalMemoryGateway` in `memory/gateway.py`). Every read and every write of facts, task notes and documents goes through it: agents, tools, the web API, onboarding, and the memory pipelines (extraction, consolidation, injection). Only `config/dependencies.py` builds the stores, and `tests/unit/architecture/test_memory_one_door.py` fails when other code calls a store directly.

| Kind | Methods |
|---|---|
| Recall | `principal_for`, `recall`, `search`, `check` |
| Facts | `add_fact`, `update_fact`, `delete_fact`, `forget_facts`, `matching_facts`, `list_facts`, `count_facts_in`, `fact_abouts`, `keeps_facts` |
| Notes | `record_note`, `recent_notes`, `successful_notes` |
| Documents | `read_document`, `read_persona`, `write_document`, `append_document`, `delete_document` |
| Upkeep | `refresh_profile`, `maintain`, `date_facts` |

Each fact or document write refreshes the profile (`user.md`) once after it succeeds, so no caller rebuilds it and none can forget to. A note write does not, because notes are not in the profile. `maintain` is the startup upkeep: re-embed, merge duplicates, date facts, move old rule and goal facts into their documents, then refresh.

`recall` and `search` share one search (`_search`: facts and notes, Section 5.7). `recall` adds the core card of the profile for a principal that may read every topic (Section 5.3). `search` returns the facts and notes alone. The `search_memory` tool calls it, and every task starts with that tool (`_ESSENTIAL_TOOL_NAMES` in `agents/base.py`), so a task can find what the core card leaves out in one call.

Context documents and facts are non-sensitive - there is no privacy tier between them - but that is not the same as unscoped. A `MemoryPrincipal` carries the calling agent's domain, and the gateway uses it to bound two things independently: which fact topics come back (Section 5.8) and which episodic task history comes back, scoped to a caller's own domain plus a shared set.

Under the gateway, `ContextStore` reads, writes, appends and deletes one document:

```python
from abc import ABC, abstractmethod

class ContextStore(ABC):
    @abstractmethod
    async def read(self, document: ContextDocument) -> str: ...      # '' if not yet written
    @abstractmethod
    async def write(self, document: ContextDocument, content: str) -> None: ...
    @abstractmethod
    async def append(self, document: ContextDocument, delta: str) -> None: ...
    @abstractmethod
    async def delete(self, document: ContextDocument) -> None: ...
```

`SQLiteContextStore` is the one implementation. The markdown-file store (`FileContextStore`) and the paragraph search over documents (`ContextStore.search`, `EmbeddingIndex`, `embeddings.db`) had no caller and were deleted.

### 5.3 The Documents

#### user.md
Facts about the user, available to all agents. Goals, preferences, schedule patterns, dietary habits, risk appetite, professional background, the people they work with. Updated continuously by the extraction pipeline. Each fact can carry the days it is true from and until; one whose last day has passed stays on record but no longer reaches prompts, and recalled facts say when they hold. north is a single, trusted assistant, so there is no separate "private" tier: anything shared with north is usable by north.

**The core card.** A task does not get all of `user.md` (9,000-12,000 characters on one install). It gets the core card (`core_card` in `memory/profile.py`): the title, Identity, Preferences, User, North stars and Judgement rules. In 47 judged tasks the sections used were User 8 times, Judgement rules 5, Identity 2, North stars 2 and Jobs 1; Education, Projects, Skills, Schedule, Health and Finances were used 0 times. The other topics reach a task through the search when its prompt matches them, and through the `search_memory` tool. This is the pattern of Letta's core memory blocks and Anthropic's just-in-time context: a small block that is always visible, and a search for the rest. The Memory page still shows all of `user.md`.

#### judgement_rules.md
A living document that writes itself entirely from watching the user make decisions. Never edited directly by the user or agents. Every approval, rejection, and answered question writes a delta to it. Confidence-scored.

```
Finance:
  - Willing to take higher risk on small cap tech          [confidence: 8/10]
  - Never approves anything over 50,000 without breakdown  [confidence: 10/10]

Health:
  - Prefers morning workouts before 9am                    [confidence: 6/10]
  - Approves high-protein meal plans automatically         [confidence: 7/10]
```

Each rule starts at confidence 1/10 (one observation = hypothesis). Confidence rises with each confirmation and decays slightly with each contradiction. The Orchestrator treats rules at 8/10 or above as reliable preferences eligible for auto-approval.

#### north_stars.md
Goals across every time horizon simultaneously. Every consequential action checks this document before proceeding.

```
Lifetime:   Financial independence, meaningful technical work at scale
5-year:     Principal or Staff engineer at a top infrastructure company
1-year:     Crush LinkedIn internship, publish ML research paper
3-month:    Ship north v1, complete CS271 with strong grade
This week:  Finish architecture spec, start Phase 2 of hallucination project
```

When two north stars conflict, the Orchestrator surfaces the tension to the user rather than resolving it silently.

#### soul.md
north's persona: its voice, values, curiosity, and sense of humour. Unlike the other documents - which describe the *user* - `soul.md` describes *north itself*. It is read by `MemoryGateway.read_persona()` and injected as a stable preamble into north's system prompt, so north keeps one consistent character across every task. A shipped default lives in `prompts/soul.md`; editing `~/.north/context/soul.md` (via `north context edit soul`) overrides it.

### 5.4 Extraction Pipeline

When a task ends, the pipeline reads the Ledger from its bookmark to the end and asks one question about each of the user's own messages: what does this tell me that is new, meaningful, and durable about this person? Every such fact in a message is kept, each on its own. It learns only from exchanges that are over. A message whose task is still running stops the read there until that task ends, and a cancelled task's messages are dropped. A task with no ending after a day was cut off, so its messages count. The Memory page shows how many messages are still unread.

Since all Ledger entries in v1 come from intentional user input (not ambient capture), the signal-to-noise ratio is already high. The extraction pipeline uses a cheap fast model (high_volume pool) and writes through the memory gateway: a fact about the user with `add_fact`, a rule or goal with `append_document`. Every write is logged to the Ledger with `source: system`.

```
New Ledger entry (source: mic):
  "I always prefer window seats, book one for my next trip"

Extraction pipeline:
  -> meaningful preference detected
  -> appends to judgement_rules.md:
       "Always prefers window seat on flights [confidence: 1/10]"
  -> Ledger write: source=system, action="extraction: judgement_rules.md updated"
```

### 5.5 Manual Context Injection

Users can feed north information directly without waiting for the extraction pipeline to learn it naturally. All three paths are logged to the Ledger with `source: manual_injection` and then processed by the same extraction pipeline.

**Via CLI:**
```bash
north context add --file resume.pdf
north context add --file sjsu_transcript.pdf
north context add --text "My LinkedIn internship starts June 2nd, team is distributed systems"
north context add --url "https://linkedin.com/jobs/view/123456"
```

The extraction pipeline decides which context document each piece of information belongs to.

### 5.6 Context Viewer

The Memory page shows the facts and the context documents, so the user has full visibility and control:
- Read all the context documents and facts
- Edit them in place (writes go through `MemoryGateway`, which refreshes `user.md`)
- See what the extraction pipeline added and when (the ledger filtered by `source: system`)
- Correct or delete wrong extractions on the page

Full visibility and control over what north knows.

### 5.7 Semantic Search

> **Superseded:** this section originally described `FileContextStore.search()` embedding whole context documents. Personal-fact recall is the atomic `FactStore` search below, run on-device. The document search had no caller and was deleted with `FileContextStore` and `embeddings.db`.

**Embedding model:** on-device, no API key. `inference/providers/onnx_encoder.py` drives `BAAI/bge-small-en-v1.5` (384-dim, CLS pooling) from its own ONNX export directly via `onnxruntime` + `tokenizers`, in preference to `fastembed` (pulls in `loguru`, banned by CODING_STYLE §22, plus `pillow`/`tqdm`/`mmh3`) or `sentence-transformers` (~2 GB via `torch`). Of the configured inference providers only Gemini sold embeddings, so a single missing `NORTH_GEMINI_API_KEY` used to disable semantic recall entirely (v1.13.0); moving on-device removed that dependency. A prior on-device attempt used a static `model2vec` model, which is a lookup table averaged over tokens and so matches on literal word overlap - measured on 220 real facts it put the right fact in the injected set 82% of the time and ranked the fact answering "what is my name" 94th. `BAAI/bge-small-en-v1.5` reaches 93% and ranks that fact 1st.

**Facts** (`~/.north/facts.db`) - `FactStore.search()`, the path `MemoryGateway.recall()` calls for personal-fact recall (Section 5.8). Each fact is its own row with its own embedding; there is no chunking.

**One search: by meaning and by words** (`utils/search.py`). Facts, task notes, tools and the ledger's search box use the same helpers. Each store keeps an SQLite FTS5 index beside its table (`context_facts_fts`, `episodes_fts`, `tool_embeddings_fts`, `ledger_fts`). Triggers keep the index in step with each insert, update and delete, and the store rebuilds it at each start. Recall ranks by meaning (cosine, with sqlite-vec) and by words (FTS5 bm25, any word of the query, stop words left out, Porter stems), and merges the two lists by reciprocal rank fusion: `score = sum of 1 / (60 + rank)`. Mem0, Graphiti and Anthropic's contextual retrieval use the same merge. An embedding misses an exact name or number ("115BAC", "PACER"); words miss a paraphrase. The ledger's search box uses all words with prefix match (`all_words_query`), as before.

**Facts** (`FactStore.search_with_ids`):
- A fact enters the merge if its cosine is 0.60 or more (`_MEANING_FLOOR`), or if it holds a word of the query. A fact in neither list is not returned, so "hey" gets no facts. The floor belongs to `BAAI/bge-small-en-v1.5`: small talk scored 0.53-0.59 against one install's 291 facts, and 28 of 30 known answers scored 0.62-0.82. The earlier floor of 0.30 let 280 of 291 facts through for "hey". A new embedding model needs the floor measured again.
- The use score (Section 5.10) is added to the cosine before the meaning list is ordered.
- Recall returns a fixed number of facts (`fact_limit`, default 10), not a cutoff by score. The cutoff it replaces (top 3, then within 0.05 of the best) gave a median of 2 facts and lost answers at rank 4 or 5.
- An ended fact (`valid_until` before today) is found again, with its "(true until ...)" label. Its merged score is multiplied by 0.95 (`_ENDED_FACTOR`). Near the top of both lists that is about three rank places, so a current fact that scores about the same goes first, and an ended fact that is clearly the better answer still comes back. A superseded fact is never returned. The profile still shows current facts only.
- When the query cannot be embedded, the word ranking alone answers.

**Model-change safety:** `utils/vector_space.py`'s `ensure_vector_space` deletes rows on a model change, which is correct for derived caches (tool descriptions, code chunks) but would destroy facts whose source documents may be gone. Facts and episodes instead use `ensure_vector_space_reembed`, which clears only the embedding column; `FactStore.backfill_embeddings` refills it as a background task at startup (220 facts in ~1.7s). Recall uses the words alone until that finishes, rather than silently comparing vectors from two different models.

**Scope:** this section's index covers the fact store. It does not index the context documents, the Ledger or the job queue. Episodic memories (Section 5.9) have their own separate embedding store.

### 5.8 Fact-Topic Gating

A relevance *score* cannot decide whether a task wants personal facts at all: measured against a real store, an unrelated prompt ("deploy to production") scored 0.678 against its best fact while a genuine personal question ("what school do I go to") scored 0.534 - the two populations overlap completely, so no threshold separates them, and tightening the margin only shrinks the unrelated prompt's injected set, never empties it.

`MemoryGateway.recall()` gates on the *caller's domain* instead. Each `MemoryPrincipal` carries `allowed_fact_topics`, derived in `memory/gateway.py` from `_FACT_TOPICS_BY_DOMAIN`:

```python
_FACT_TOPICS_BY_DOMAIN = {
    "engineering": frozenset({"preferences"}),
}
```

plus `identity` and `user` topics, always allowed everywhere - the user stated those directly, so no domain is denied them. `engineering` is deliberately the narrow one: a coding prompt about a bug pulled "the user is familiar with PyTorch" and a fact that matched only on the word "fail", both plausible by cosine score and useless to the task. A domain absent from the map (`general`, and any newly added agent) stays **unrestricted** rather than silently blind - the safe default until someone has measured that domain the way `engineering` was measured. The core card of `user.md` (Section 5.3) is gated the same way: it is served only to unrestricted principals, because serving it to a topic-scoped caller would hand back by another route exactly what the scoping just excluded.

What this does not solve: within an unrestricted domain, there is still no per-task signal deciding whether *this particular* prompt wants personal facts - `general` recalls against the raw prompt text on every turn, including one-word acknowledgements. See "Task-Level Fact Recall Gating" in Section 15 for the still-unshipped fix.

### 5.9 Episodic Memory

The episodic memory layer gives north a growing record of what it has actually done - not just facts about you, but memories of specific past tasks.

**What is stored:** a background consolidator (`memory/consolidator.py`) projects the ledger into `~/.north/episodic.db`, writing one summary per task of the form `Task: <prompt truncated to 200 chars>\nResult: <agent output truncated to 500 chars>` with an embedding and an outcome (`success`/`failed`/`cancelled`). It is the single writer, so failed and cancelled tasks are recorded too. Episodes older than 365 days are pruned on write; the row count is uncapped for now.

**Retrieval:** before each agent run, the memory gateway asks the episodic store for 3 past episodes (`EpisodicStore.search_with_ids`). The results go into the agent's context as a `## Relevant past context` section of bulleted summaries. The store does these steps:
1. It ranks the episodes by meaning (sqlite-vec) and by words (FTS5 over the summaries), and merges the two lists by rank (Section 5.7). Without an embedding, the word ranking alone answers.
2. It puts the merged score on a 0..1 scale (1.0 is first in both lists) and adds a recency weight in the style of Generative Agents: `0.1 x 0.5^(age in days / 30)`. A note from today gets 0.05 more than a note from 30 days ago, about three rank places in both lists. So a newer note wins a near tie and does not beat a clearly better match. Generative Agents uses a half-life of about 6 hours for one simulated day; north's notes cover a year, so the half-life is 30 days.
3. A note from the caller's workspace gets 2.0 more, so it comes before any other note, as before. Domain and project stay filters.
4. It chooses the notes by maximal marginal relevance (lambda 0.7) over the note embeddings: `0.7 x score - 0.3 x (highest cosine to a note already chosen)`. Three tries at one task then do not fill all three places.

```
## Relevant past context
- Task: Search for internship applications due in June
  Result: Found 4 open applications: Stripe, Databricks, Cloudflare, Figma...
- Task: Draft follow-up email to Stripe recruiter
  Result: Email drafted and queued for approval...
```

This makes north progressively more context-aware about your patterns without the agent needing to re-search past ledger entries itself.

**Storage:** `~/.north/episodic.db`, schema:

```sql
CREATE TABLE episodes (
  id         TEXT PRIMARY KEY,
  task_id    TEXT,              -- one episode per task (upsert)
  domain     TEXT NOT NULL,     -- gates which agents may recall it
  outcome    TEXT NOT NULL,     -- success | failed | cancelled
  summary    TEXT NOT NULL,
  embedding  TEXT,              -- JSON float array, null if embed call failed at write time
  timestamp  TEXT NOT NULL,
  updated_at TEXT
)
```

**Scope:** episodic search is over this table only.  The context documents and the episodic store are complementary: context documents hold durable facts about you; the episodic store holds memories of specific past interactions.

### 5.10 Memory Use and the Use Score

Recall returns an id with each item: `fact:<id>`, `episode:<id>`, and `profile:<heading>` for each section of the core card. The `memory_recalled` event lists the ids, never the text.

When a run completes, `Agent.run` starts `memory/memory_use.py` in the background. The run does not wait for it.
- One call, the `memory_use` part, routed as background work, gets the items, the task, the run's tool calls and the answer. It marks each item used or not used.
- A use counts only when the judge quotes words that are in the answer or the tool calls.
- The run gets a `memory_used` event. `memory/use_store.py` (`~/.north/memory_use.db`) adds one to each item's loaded count, and to its used count when it was used.

`FactStore.search_with_ids` takes a `boost` function. `MemoryGateway` passes `0.1 × (rate − 0.5)`, where the rate is `(used + 1) / (loaded + 2)`.
- The boost is added to the cosine before the meaning list is ordered (Section 5.7).
- The meaning list holds up to 50 candidates, so a used fact past the top can move in.
- A fact never loaded has a rate of 0.5 and does not move.

The profile puts its core topics, the goals and the judgement rules first. A task gets only that part, the core card (Section 5.3). Recall skips a fact that the core card already shows as a line; a fact that only another topic shows still comes through.

The evidence is in `experiments/memory_recall/README.md` (issues #85, #86, #89, #91).

---

## 6. The Orchestrator

The Orchestrator is the brain of north. It sits between the Perception Layer and the agent. Its job: receive a task, check it against your goals when it acts outside north, run it on north, and handle failure.

### 6.1 Request Flow

Every task goes straight to north. There is no planner: one used to classify every task and pick an agent with a model call, about 4 seconds in front of every answer (median of 75 real tasks, up to 12), to choose the one agent there was.

```
Input arrives (dashboard, terminal, Telegram, a schedule, a webhook)
       |
       v
North Star check - only when the ask acts outside north
  -> task_intent.is_consequential(): the ask's words (send, apply, buy, delete, create a flow/skill/tool),
     with the session goal and recent dialogue, so "yes, go ahead" after "send it" counts
  -> reads north_stars.md; aligns: go on; conflicts: a card, and nothing runs until you decide
  -> Ledger write: north_star_check_[aligned|conflict]
       |
       v
North runs the task (AgenticLLMAgent's ReAct loop)
  -> a plain overview of the chosen repository runs with the quick read-only profile
  -> every change goes to the Approval Layer as it is made
  -> Ledger write: agent_completed, then task_completed or task_failed
```

### 6.2 Trivial and consequential

**Trivial:** questions, lookups, summaries, plans. No north star check; the answer is shown when north finishes.

**Consequential:** sending, applying, buying, deleting, or creating north's own flows, skills and tools. Checked against your goals first; the changes themselves still ask through the Approval Layer.

### 6.3 Trivial Task Output Path

Trivial tasks skip the north star check and the Approval card. After north completes:
- The result is written to the Ledger with `status: completed`
- An Information card notification is sent to the user
- The result is shown in the CLI output or the TUI activity feed
- No user action is required to proceed

### 6.4 North Star Check

A single reasoning pool call that reads `north_stars.md` and evaluates whether the requested task aligns with active goals across all time horizons. Checks bottom-up: this week first, then upward through 3-month, 1-year, 5-year, lifetime.

- Aligns: proceed to routing
- Conflicts: surface the specific tension to the user before any work is done. Never silently resolve a north star conflict.

Example tension surface notification:
```
"You asked to book a weekend trip. This falls during your north sprint week
(3-month goal: Ship north v1). Estimated cost is 18,000 against your savings
target. Do you want to proceed?"
  [Proceed anyway]  [Cancel]
```

### 6.5 Routing Decision

A single reasoning pool call that reads the agent registry (all folders present in `/agents`) and produces a structured execution plan. The registry is read at runtime. Adding a new agent folder makes it automatically available for routing without any Orchestrator code changes.

```json
{
  "task_id": "abc123",
  "intent": "Help me prep for my first week at LinkedIn",
  "parallel_groups": [
    ["job", "university"]
  ],
  "dependencies": {},
  "agents_involved": ["job", "university"]
}
```

Groups run in order. Within each group, agents run simultaneously. Dependencies are resolved between groups.

**Note on agent selection:** The Orchestrator selects agents strictly based on registered agent domains and task content. It does not invent agents or use agents from outside the registry. If a task involves a domain with no registered agent, the Orchestrator routes to the closest available domain and flags the gap in its output.

### 6.6 Task Context Object

The Task Context Object is the shared scratch space for the agents in one task.
Each agent's result is written here; the Orchestrator reads them back. Agents never
communicate directly and never block on one another.

```sql
CREATE TABLE task_state (
  task_id       TEXT NOT NULL,
  agent         TEXT NOT NULL,
  key           TEXT NOT NULL,
  value         JSON,
  status        TEXT,           -- pending | completed | failed | awaiting_input
  written_at    DATETIME,
  PRIMARY KEY (task_id, agent, key)
)
```

All tasks share one SQLite file at `~/.north/tasks/tasks.db`, with a `task_id` column
scoping each task's rows. Earlier versions used one file per task.

**The interface is write-and-collect, not request-response.**

```python
await task_context.write(task_id, agent="general", key="output", value=..., status="completed")
await task_context.update_agent_status(task_id, "general", "failed")
everything = await task_context.get_all(task_id)   # {agent: {key: value}}
```

There is deliberately **no blocking read**. An earlier design had agents call
`read(key, timeout=...)` and suspend on a condition variable until a peer wrote
that key. Nothing ever used it, because the pipeline is sequenced rather than
concurrent-with-dependencies: `ExecutionPlan.dependencies` orders the *groups*
(`_compute_parallel_groups`), and each group's results are injected into the next
group's prompt as text (`_execute_hierarchical_groups`), alongside the handoff
artifacts each stage writes to `<NORTH_HOME>/tasks/{task_id}/`. That is easier to
follow and to debug than agents suspended on each other, and it is what actually
runs. If genuine parallel-with-dependencies execution is ever needed - two agents
running while a third waits on both - the wait can be rebuilt against this store,
which already holds the state.

`get_all()` also backs failure recovery: `FailureHandler` reconstructs a partial
Task Context from the Ledger so a retry never re-runs agents that already
succeeded (§6.7).

Every write is logged to the Ledger with `source: system`.

**Task Context Object cleanup policy:**

Task SQLite files are cleaned up by a daily cron job (`task_context_cleanup`, runs at 3:00 AM) to prevent unbounded accumulation:
- completed, cancelled, and failed task internals: deleted after 365 days
- pending or running tasks with no update in more than 24 hours: treated as stale, marked failed, then retained for 365 days
- agent-run rows, events, and per-run skill usage follow the same 365-day window

**Handoff artifact cleanup policy:**

The same daily job sweeps `<NORTH_HOME>/tasks/<task_id>/` - the research notes,
specs, implementation notes and QA reports agents write during a run, which the
web cockpit lists under Artifacts. Nothing removed these before: one directory
is created per task and only losing best-of-N candidates were cleaned up, so an
install accumulated one directory for every task it had ever run.

- empty directories: deleted regardless of age (they hold nothing to read)
- directories with content: deleted after `handoff.retention_days` (default 365)
- directories for tasks still running: never touched

Age is taken from the newest artifact in the directory, not the directory
itself, so a long task that writes its QA report late is not aged out on when it
started. Setting `handoff.retention_days` to 0 keeps everything that has content.

The complete ledger trace follows the same 365-day window. Cleanup permanently
keeps the newest non-empty `agent_completed` entry and newest terminal task
marker for every task, so sessions continue to show North's final response and
accurate status after routing, tool, cost, model, and verification details
expire. Daily online backups include both `ledger.db` and `web.db`, preserving
the response and the session-to-task link together.

### 6.7 Failure Handling

`classify_error(exc)` in `failure_handler.py` maps any exception to a stable string tag before any retry or notification logic runs. The tag is written to `LedgerEntry.error_type` so failure patterns are queryable from the Ledger.

```python
classify_error(RateLimitError())       # -> "rate_limit"
classify_error(asyncio.TimeoutError()) # -> "timeout"
classify_error(httpx.RequestError())   # -> "network"
classify_error(json.JSONDecodeError()) # -> "parse_error"
```

When an agent fails, the Orchestrator uses the classified error type to determine the appropriate response:

```
rate_limit    -> auto-queue with cooldown. no notification yet.
               -> silent retry after cooldown period
                  (cooldown duration read from Retry-After header in API error response)
               -> if retry succeeds: continues normally
               -> if retry fails again: notify user

timeout       -> retry once immediately
               -> if succeeds: continues normally
               -> if fails: notify user

network       -> retry once
               -> if succeeds: continues normally
               -> if fails: notify user

logic_error   -> notify immediately. do not retry.
context_overflow -> notify immediately. needs user input to resolve.
```

**Failure notification card:**
```
"Finance agent failed: rate limit resolves in approximately 2 minutes."
  [Retry Now]  [Queue for Later]  [Cancel Task]
```

- **Retry Now:** Orchestrator reads `agent_output` from Ledger for all completed agents, reconstructs Task Context Object, retries only the failed agent
- **Queue for Later:** creates async job in job queue with a `retry_after` timestamp. Silent retry after an exponential backoff cooldown. Sends notification on completion.
- **Cancel Task:** writes cancellation to Ledger with `status: cancelled`. Task closed.

**Token preservation:** because the Ledger stores `agent_output` (full structured JSON) per agent per task upon completion, a failure in a later agent never wastes work already done. The Orchestrator reconstructs partial Task Context Object state from the Ledger without re-executing completed agents.

### 6.8 Orchestrator REST API

The Orchestrator exposes a local REST API, on `localhost:8000` unless started on another port; the server records where it listens in `<NORTH_HOME>/run/server.json` (0600), which is how the CLI finds it. Both the CLI and the TUI are clients of this API. The notification callback server also calls this API when the user taps an action button.

All endpoints require the shared secret header `X-North-Secret: {secret}` (see Section 9.1), or a dashboard session. Before sending the secret, the CLI asks the server to prove it holds it (`GET /health/proof?nonce=`, answered with an HMAC of the nonce), so nothing else listening on the port receives it. A dashboard session is issued only to a browser signed in here: once, by the one-time link `north web` asks for with the secret (`POST /web/api/pair`), then by the key that sign-in leaves in the browser's cookies. Being on the same machine is not enough.

```
POST   /orchestrator/task                -> submit a prompt
GET    /orchestrator/tasks               -> list all active tasks
GET    /orchestrator/task/{id}           -> get task status and output
DELETE /orchestrator/task/{id}           -> cancel a task

GET    /orchestrator/ledger              -> view ledger entries (paginated)
GET    /orchestrator/ledger?task_id=x    -> filter by task
GET    /orchestrator/ledger?run_id=x     -> filter by one agent invocation
GET    /orchestrator/ledger?agent=x      -> filter by agent
GET    /orchestrator/ledger?source=x     -> filter by source type
GET    /orchestrator/tasks/{id}/runs     -> inspect the task's agent-run tree
GET    /orchestrator/runs/{id}/events    -> inspect durable events for one run

GET    /orchestrator/agents              -> list registered agents
POST   /orchestrator/agent/run           -> manually trigger an agent
POST   /orchestrator/agent/create        -> scaffold a new agent

GET    /orchestrator/context/{doc}       -> read a context document
PUT    /orchestrator/context/{doc}       -> overwrite a context document
POST   /orchestrator/context/add         -> manual context injection

GET    /orchestrator/jobs                -> list job queue (filterable by status)
POST   /orchestrator/jobs                -> create a job
DELETE /orchestrator/jobs/{id}           -> cancel a job

GET    /orchestrator/inference/costs     -> inference cost summary
GET    /orchestrator/inference/models    -> the models north can reach, by capability

GET    /orchestrator/tools/confidence    -> tool confidence scores per agent

GET    /orchestrator/stream/{task_id}    -> SSE stream for real-time task progress (tokens,
                                            tool calls, approval cards, completion)

POST   /orchestrator/approval/respond    -> receive approval decision from callback server
                                            (body: card_id, decision, chosen_option, values)
                                            `values` are the edited field values for a card
                                            carrying work; merged against the issued card,
                                            never trusted as sent

POST   /orchestrator/transcribe          -> transcribe raw audio bytes via OpenRouter Whisper
                                            body: raw WAV/MP3 bytes
                                            returns: {text, model_used, cost_usd}

GET    /orchestrator/settings            -> read current user settings (strategy mode, etc.)
POST   /orchestrator/settings            -> update user settings

GET/POST /web/api/setup                  -> resumable/skippable dashboard setup progress
GET/POST /web/api/browser/profiles       -> the profiles in user settings, not flow bindings
POST   /web/api/browser/profiles/discover -> explicit names/directories-only local discovery
POST   /web/api/browser/profiles/{id}/test -> bounded browser preflight through Tool.execute

POST   /orchestrator/webhooks/{source}   -> receive an external event and submit it as a task
                                            auth: X-Webhook-Secret header (same shared secret)
                                            body: {prompt, context?}
                                            source: any string identifying the origin
                                                    (e.g. gmail, github, calendar, finance)
                                            returns: {task_id, status, source}
```

---

## 7. Agent Layer

Dashboard setup is a guided walk over the same components Settings > Connections shows:
AI providers, coding agents (their own probe: installed, recent enough, logged in), browser
profiles, and reading the person's files. It does not create another runner, credential
store, profile router or permission system. Setup detects timezone only if Settings has none.
Reading personal files (bootstrap) is opt-in: it starts only from Setup's "Read my files";
startup only resumes a run the person started that paused. Each concept has one page:
Settings holds preferences and connections, Approvals holds waiting cards, past decisions
and safe actions, Memory holds documents, facts and episodes, System is read-only health,
model choice and cost. Artifacts are grouped by the flow, session or task that made them;
durable notes live in <north home>/notes/<task id>/ (the agent is given the path under
`## Notes Directory`) so they stay grouped and are never pruned.
Browser profiles have owner-defined purposes; the agent selects an enabled `profile_id`
per tool call from task context and asks through the central policy when ambiguous.
Existing profiles go through TaskWindow (MIT, github.com/clawnify/taskwindow), audited at
0.2.13 and pinned: its extension is vendored byte-identical under resources/taskwindow and
loaded unpacked, so Chrome never updates it; its daemon is pinned by npm lockfile and
installed with scripts disabled under NORTH_HOME/runtime/taskwindow. North patches one
line: upstream hands the daemon key to any request claiming the Web Store origin, which
a local program can forge, so pairing takes only a one-time code. A daemon that differs
from the audited copy is not started, and its daily update check is off.
Each existing profile gets its own daemon (own port, own key) and its own copy of the
extension at NORTH_HOME/browser/taskwindow/<profile>/extension. One-time setup: the
person loads that folder in the profile (Developer mode, Load unpacked); a short-lived
code in the folder pairs it. Every copy carries one manifest key, so all of North's
copies share one extension ID: Chrome lets only one extension ID debug at a time,
and copies with different IDs locked each other out. Preflight proves the profile:
the connected extension must have North's ID, and Chrome's own Secure Preferences
must show this profile, and no other, loading this profile's folder, which held
this daemon's pairing code. Another debugger extension (e.g. Claude in Chrome)
blocks North while it is driving a tab, and vice versa.
No credential copying, no remote-debugging prompt, no silent profile fallback.
Preflight proves connection/profile identity, not site login. Managed profiles keep
chrome-agent and its `chrome://version` identity check; agents can no longer pass
`connect` or `copy_cookies` to reach the user's own Chrome.
Work happens in one background TaskWindow window per profile, in a tab group per
North task; TaskWindow never focuses a tab or window, and agents see only their own
group's tabs. The task key is derived from the daemon key and task ID, so a restarted
North resumes the same tabs. Groups survive pauses (30 days idle); close affects only
the task's tabs. Creating that window can still raise Chrome on macOS, so around
the first tab of a task North watches the frontmost app (utils/desktop.py) and, if
Chrome jumped in front of the person's app, hands the front back once. North's own
page reads retry a Chrome debugger detach caused by a page switching sites; page
actions never retry. North tags elements it inspects (`data-north-uid`) and clicks by
position through TaskWindow's real input events, after checking the element still has
the role and name the approval card described. If North is not running, Chrome keeps
its windows; a disconnected profile reconnects within about 30 seconds, and a closed
one is opened in the background (`open -g`). An unknown page-action outcome writes a
marker under NORTH_HOME/browser/taskwindow/<profile>/tasks that blocks later page
actions for that task until close; reads stay available for review. Tool errors
TaskWindow reports are definite failures; timeouts and lost connections are not.
Pending handoffs block following calls. Every question, including a physical handoff,
uses the same mode policy; an automatic answer is not evidence the physical action occurred.
Managed profiles are reused across tasks, with task-specific tabs, and ordinary close
never purges login data. Profile edits invalidate pending approvals and readiness evidence.

Executable skills may declare `artifacts` as an array of string file paths in their
output schema. FlowRunner checks these paths with the existing nonempty-file helper
before advancing the step, for manual, test and scheduled runs. Relative paths resolve
against the server-granted workspace; without one they must be absolute. Missing or
empty files pause the run at that step with the invalid paths, preserving earlier
outputs and using ordinary resume/approval handling. Verified paths join configured
`produces` evidence in run history. This proves file presence, not content quality,
freshness, or permission to send anything. Other artifact shapes are not file claims.

MCP adapters remove North's injected `workspace` and `task_id` from external
arguments unless the tool's schema explicitly declares those names. The same
argument projection describes an approval and invokes the server; internal
context stays on the original ToolInput for policy and tracing. Other unknown
arguments are not silently dropped. Server annotations and the existing central
approval gate still decide whether a call may run.

`mcp_client/` connects through the official MCP SDK (the `mcp` package, pinned).
It speaks both protocol eras: it asks a server with `server/discover` first and
falls back to the `initialize` handshake. An `mcp.json` entry names a local server
with `command`/`args`/`env`, or a hosted one with `url` (https) and `headers`, for
example `{"url": "https://host/mcp", "headers": {"Authorization": "Bearer ..."}}`.
A hosted server that signs in with OAuth in a browser is not built in: run it
through `npx mcp-remote <url>` as a local `command`, which handles the sign-in.

Agents are domain specialists. Each knows one domain and operates only within it. They do not talk to each other directly. All communication goes through the Task Context Object managed by the Orchestrator.

### 7.1 Agent Set

North is the one agent:

| Agent | Responsibilities |
|-------|-----------------|
| north | Everything: chat, research, writing, smart home, and code, which it hands to the installed Claude Code / Codex |

A specialism is a skill on north (news briefing, wellness coaching, smart home control, job applications), never an agent of its own: an agent that is only a prompt is a skill. There are no personal agents, no delegation between agents, no multi-agent plans and no result synthesizer.

North subclasses `AgenticLLMAgent` (a ReAct loop with native function calling).

### 7.2 Folder Structure

```
/agents
  /north
    agent.py              <- NorthAgent, a thin AgenticLLMAgent subclass
    config.yaml           <- agent: north, and the tag of the skills it is offered
    prompts/
      system.md           <- north's system prompt
```

**config.yaml:**
```yaml
agent: north
domain: general            # north is offered skills tagged `general`; `engineering` ones are not
output_format: structured_json
version: 1.0.0
class_name: NorthAgent
```

Skills and flows saved before north was the one agent name `agent: general` in their execution contract. North reads none of it (it runs every step), and keeps it as written: an active flow's fingerprint includes it, and changing it would send the flow back to be tested.

### 7.4 Global Tool Catalog

`ToolRegistry` (`tools/registry.py`) walks every tool package directory and registers each
`Tool` subclass it finds. Directory names organize implementations; they do not create
agent allowlists. Every registered tool is eligible for every agent.

At task start, the agent searches the tool-description embedding index using its task, role,
selected skills, and current plan. The top relevant tools are injected as function schemas.
Exact names in the task or selected skills and essential loop controls are force-included.
If the index is unavailable, north exposes the full catalog rather than
silently losing capabilities.

The built-in `find_tools` control searches the same global catalog and adds matches to the
next loop iteration, so an agent can recover when its initial subset missed a capability.
Tools created or discovered at runtime join the catalog immediately. Confidence remains
per agent and affects ordering/reliability hints, never eligibility.

### 7.5 Confidence Scoring and Persistence

Every tool edge in the graph carries a confidence score from 0.0 to 1.0. Scores are updated after every tool use via an **exponential moving average (EMA)** with a base smoothing factor α = 0.10 (it scales up on consecutive failures, see below):

```python
outcome = 1.0 if was_helpful else 0.0
new_confidence = clamp(0.10 * outcome + 0.90 * current_confidence, 0.0, 1.0)
```

The EMA means recent behavior dominates: a tool that failed early but now succeeds reliably recovers its score in ~10 successful uses.  The old fixed-delta approach (`+0.05 / -0.03`) took ~27 successful uses to recover from a low score - far too slow for the system to adapt.  Default prior for unseen tool pairs: 0.50.  Reliable filesystem/shell tools are seeded at 0.80 on startup via `seed_defaults()`.

**Persistence:** confidence scores are stored in `~/.north/tools.db`, a dedicated SQLite database. This is separate from the Ledger (event log) and separate from the Task Context Object (per-task scratch space). `tools.db` is the authoritative source for current confidence state.

```sql
CREATE TABLE tool_confidence (
  agent                TEXT NOT NULL,
  tool                 TEXT NOT NULL,
  confidence           REAL NOT NULL DEFAULT 0.5,
  uses_total           INTEGER NOT NULL DEFAULT 0,
  uses_helpful         INTEGER NOT NULL DEFAULT 0,
  consecutive_failures INTEGER NOT NULL DEFAULT 0,
  last_updated         DATETIME NOT NULL,
  PRIMARY KEY (agent, tool)
)
```

`consecutive_failures` is used to scale the EMA alpha on repeated failures (α doubles per consecutive failure, capped at 0.5), so a tool that keeps failing loses confidence much faster than one that occasionally fails.

On Orchestrator startup, all confidence scores are loaded from `tools.db` into memory. Every tool use updates the in-memory score and writes the update to `tools.db` in a single atomic transaction (`BEGIN IMMEDIATE`) so two concurrent updates for the same (agent, tool) cannot clobber each other. Every confidence update is also logged to the Ledger with `source: system`.

**New agents:** a new agent starts every tool at the global default confidence.

### 7.6 The AgenticLLMAgent ReAct Loop (Function Calling)

Domain agents that extend `AgenticLLMAgent` run a ReAct loop using the OpenAI-compatible **function calling API** instead of JSON-in-text prompting.  This is the default for all v1 domain agents.

**Why function calling instead of JSON-in-text:**

The previous approach required the model to produce a raw JSON string matching a hand-crafted schema, then parsing it with `json.loads()`.  This failed silently when models wrapped output in markdown fences, produced partial JSON, or hallucinated tool names.  Function calling offloads schema enforcement to the provider: the model receives typed function definitions and returns a structured `tool_calls` object.

**Loop:**

```
messages = [system_prompt, user_message_with_task_and_context]
tools    = [typed function defs from tool.schema() for each tool]
           + [request_approval, ask_user, find_tools]

loop (max iterations, configurable, default 40):
  compact older tool results in messages to preserve context window
  response = complete_with_tools(messages, tools, token_callback)

  if response.type == "message":
    stream tokens to SSE; return final answer      # done

  if response.type == "tool_calls":
    run read-only calls in parallel; run mutating calls one at a time
      under a per-workspace lock
    record confidence via ConfidenceTracker
    emit tool_called + tool_result SSE events
    append assistant tool-call turn + tool results to messages
    continue
```

**Token streaming (Section 8.7):** when the model produces a text response (the final answer), individual tokens are forwarded to the caller via an async `token_callback`.  `AgenticLLMAgent` passes a callback that emits `token` SSE events, so connected clients (the CLI stream and the TUI) render the response progressively as it arrives.

**Tool schemas:** every `Tool` subclass declares a `parameters_schema` class variable (JSON Schema object).  The base class `schema()` method wraps it in the OpenAI function definition format.  Tools without an explicit schema use `{type: object, additionalProperties: true}` as a safe default.

**`request_approval` tool:** a synthetic tool injected into every agent's tool list, for one thing that takes several calls (fill a form and submit it).  The agent names each call exactly as it will make it; `ToolRegistry.ask_ahead` prepares each as `Tool.execute` would and `Approvals.decide_ahead` decides them together, on one card when the mode asks, so those exact calls then run once each without another card.  A single call needs no `request_approval`: the tool asks.  With `wait: false` it instead leaves finished work for the user and carries on.  One card per requirement (CODING_STYLE §7.3).

### 7.7 The If-Unsure-Ask Rule

Agents follow a clear decision hierarchy when they encounter ambiguity:

1. Check Context Layer and `judgement_rules.md` first. The answer is probably already there.
2. Make a reasonable default, proceed, and flag it clearly in the output for the user to override via the Approval card.
3. If the decision is consequential and no clear default exists: stop and ask, by calling the `ask_user` tool that is injected into every agent's tool list (`agents/agentic_llm_agent.py:_ask_user`).

`ask_user` routes through the shared `UserInteraction` mediator: it surfaces a Question card, fires the notifier, and suspends that agent until the user answers or the timeout elapses. The answer is returned to the agent as the tool result, so it continues with the real value rather than an assumption. A learned judgement rule may answer it automatically, and in autonomous mode no card is raised at all - the agent is told to decide with its best judgement and state the assumption. Every answer is written to the Ledger from a *learnable* source (`clarification`), so the extraction pipeline folds it into `judgement_rules.md` and the same question is not asked twice.

---

## 8. Inference Router

The Inference Router selects the appropriate LLM for every inference call in the system. Fully dynamic: no hardcoded model names in application code, no static config file for model assignments, and no quality table maintained by hand. Which model serves a call is decided from **downloaded model data** - measured coding and agentic scores, declared capabilities, published context windows and prices - ranked per part of the task.

### 8.1 Providers

Inference is served by a `ModelDispatcher` that fans out across multiple providers. A shared provider registry owns setup metadata, authentication type, construction, and fallback order. API-key providers and rotating OAuth providers share the same credential contract, while wire transports remain provider-specific. Any one configured provider is enough to start North.

| Provider | Authentication | Notes |
|---|---|---|
| OpenRouter | `NORTH_OPENROUTER_API_KEY` | Broadest model catalogue; embeddings; fallback for all tiers. |
| Groq | `NORTH_GROQ_API_KEY` | Optional. Free-tier fast completions; Whisper transcription. |
| Gemini | `NORTH_GEMINI_API_KEY` | Optional. Free-tier completions; embeddings. |
| OpenCode Zen | `NORTH_OPENCODE_ZEN_API_KEY` | Optional. Free and paid completion models. |
| Local embeddings | none | Always present. Serves the EMBEDDING capability on-device (BAAI/bge-small-en-v1.5, the model's own ONNX export driven by onnxruntime in `inference/providers/onnx_encoder.py` - no torch, no network). No chat models, so completion routing is unaffected. |
| OpenAI Codex | Browser OAuth | Experimental Responses transport; North retains its own tool loop and locally records response/item/request IDs, event types, and rate-limit metadata per agent run. |

All providers share the same `Provider` protocol (`inference/provider.py`) and are registered into a single `ModelDispatcher` at startup via `inference/factory.py:build_router()`. OAuth tokens are owned by North, atomically persisted with private permissions, and refreshed per request through the shared credential interface.

### 8.2 Model Routing

Selection is driven by fetched facts, not by model names. One router, the chain (`inference/routing/router.py`), picks every model; `NORTH_ROUTING` and the pool router were removed in b28c64d. Each pick is written to `models.db`, and `north routing` shows why each part ran on its model.

**The facts layer (`inference/facts/`).** Two catalog sources are merged onto a canonical model identity:

| Source | Supplies | Rank |
|---|---|---|
| OpenRouter `/models` | context, price, `supported_parameters` (tools / reasoning / structured), modalities, Artificial Analysis coding / agentic / intelligence indices | declared |
| LiteLLM `model_prices_and_context_window.json` | context, price, function-calling / reasoning / response-schema support across 40+ providers | declared |
| OpenRouter `/models/{id}/endpoints` | per-upstream price, quantization, uptime | declared |
| Provider catalogs | which models exist where, and on what terms | declared |
| Runtime observation | contradictions only - a declared capability that fails twice | observed |
| `capabilities_from_model_id` | last resort for models no source describes | inferred |

Merge rules: highest rank wins, ties break on recency; a declared value is believed **in both directions**, so a source that lists a model's parameters and omits tools is saying it has no tools; observation can only contradict a declared capability, never assert one, and needs two independent failures - a `MODEL_CAPABILITY` failure records a witness against the declared fact and writes `OBSERVED false` once two distinct endpoints agree, which then survives later refreshes re-declaring it; facts cross providers, endpoint terms (price, limits, entitlement) never do. Every model carries `supports_completion`, checked for every chain rather than per part: embedding, transcription and image models share the same catalogs and are far cheaper, so without that floor a cheapest-first part selects them. Everything is persisted to `~/.north/models.db` with per-field provenance, so North keeps routing when a refresh fails or the machine is offline, and `updated_at` makes staleness visible.

**Canonical identity (`inference/facts/identity.py`).** `openai/gpt-5.1-codex`, `gpt-5.1-codex` and `anthropic.claude-opus-5` all reduce to one join key. Only *known variant* suffixes are stripped (`:free`, `:batch`, `-preview`, `-free`) - never version or size tokens, so `gpt-5.1-codex` and `gpt-5.1-codex-max` stay distinct. Over-merging silently routes work to a different model than intended, so the rule is deliberately conservative.

**Parts (`inference/routing/parts.py`).** Every LLM call already carries a `component` label; it is now the routing key. The coder is ranked on measured `coding_score`, the architect on `intelligence_score`, the planner on cheapest-above-a-quality-floor, and `coder:compact` - which runs *inside* the coder's own loop - on cheapest, so the coder gets the best model while its own summaries run free. Profiles are data, overridable per install under a `routing` key in `settings.json`. Requirements the profile does not state are derived from the request: a call carrying tools needs tool support, a 47k-token prompt needs a 47k window, `json_mode` needs structured output.

**Chains (`inference/routing/chain.py`).** A chain is *every* qualifying model for a part, ordered best first, with the free tier as its tail rather than a separate fallback list - two lists is how a reviewer forced off the coder's model silently got it back once the primary ran dry. One ranking axis per part; cost is a filter (`max_price`) and the tie-break, never blended into the score. Ordering is deterministic, so per-task stickiness is redundant. Models with no measured score are ranked by a price-percentile prior derived from the catalog's own score distribution, capped at the measured median so a guess can never lead a chain.

Chains are rebuilt only when the catalog is, so the hot path never touches SQLite; a call only *narrows* its part's cached chain (~0.2 ms). Context and payload limits are kept distinct - compaction fixes one and is useless against the other - so only a genuine context overflow raises `ContextTooLargeError`. An endpoint whose provider is not currently configured is skipped with a reason rather than failing its model, and an agent's `model_pool` survives as an ordering hint (`fast_cheap` makes a quality-ranked part cost-ranked; `reasoning` does the reverse) without ever changing which quality axis a part uses.

**Failure scope (`inference/failure.py`).** Every failure declares what it implicates, decided from the response's own evidence rather than from the exception type, and wider scopes require more evidence:

```
REQUEST           this call only - nothing is cooled
MODEL_CAPABILITY  this model cannot do tools / JSON -> an OBSERVED contradiction
MODEL             404, deprecated, model-level rate limit
ACCOUNT_PAID      paid endpoints on this provider only - the free tier keeps working
PROVIDER_AUTH     genuinely bad key; needs an action, so no retry timer
PROVIDER_DOWN     only by corroboration - N distinct models in a window
```

A 401 carrying a billing marker is an entitlement fact about the account, not an auth failure: it marks that provider's *paid* endpoints and leaves its free models untouched. `PROVIDER_DOWN` is unreachable from a single call.

**Decision log (`inference/decisions.py`).** One row per selection in `models.db`: the part, the derived requirements, how many models were considered, every skip with its reason, the winner and the outcome. `north routing` prints it, reading `models.db` directly so it works with the server offline. Exhaustion reports itself - *"47 considered: 30 need billing, 12 rate-limited, 5 context too small"*, or the requirement nothing met - rather than a bare count. Retention follows the task-cleanup window.

### 8.2.1 Model Catalog Refresh

Each provider exposes a `refresh()` method that fetches its live model list; `ModelDispatcher.refresh_catalog()` calls every registered provider concurrently and rebuilds the registry the chains are built from. It runs once at startup and then every `inference_pool_refresh_interval_seconds` in a background task.

**Refresh failure handling:** if one provider's refresh fails, `refresh_catalog()` logs a warning and keeps that provider's previously loaded models. The Orchestrator keeps accepting tasks in all cases.

**Error-triggered refresh:** on a retryable agent failure, `_maybe_refresh_catalog_background()` in `orchestrator.py` schedules a background refresh, at most once a minute (`POOL_REFRESH_COOLDOWN` in `orchestrator/constants.py`), so a 404 from a retired model ID is followed by current IDs without hammering the providers' `/models` endpoints.

`ModelDispatcher.models_by_capability()` groups the registry by what a model can do (reasoning, tools, vision, embeddings, ...) for the model lists of the Settings page's Models panel and `north models`. It is display only; routing never reads it.

### 8.3 Inference Strategy

The Models panel on the Settings page is the one place models and power are set (#80). It has a Default row and a row for each kind of work (`WorkKind` in `config/strategy.py`): your tasks, checks, approvals and background. `kind_of` in `inference/routing/parts.py` says which kind each part is; a part named nowhere is your tasks. A kind with no row of its own is "Same as default". A row is Auto with a power, or a model you chose. `POST /orchestrator/settings` changes rows by name (`{"models": {"background": {"model": "", "power": "eco"}}}`); they are persisted to `~/.north/settings.json`. "Switch to eco mode" and `/power` set the Default row's power.

Power (eco, cruise, sport) reshapes an Auto row's chain ordering and never its requirements; default **cruise**.

```
eco     every part cheapest-first, keeping its quality floor
cruise  each part's own profile (default)
sport   every part ordered on quality; cheapest-first profiles are dropped
```

A part that needs tools still needs tools at every setting. Under a chosen model there is nothing to order: that model is the only one called, and if it fails the call stops. The Default row's power is shown in the TUI status bar.

### 8.4 Parts, not priorities

A request says what it is through its `component` label (`north`, `approval_decider`, `critic`, ...), and the router picks the model from that part's profile (`inference/routing/parts.py`) plus what the request itself needs (tools, JSON, context size). There is no per-call priority: `PoolPriority` and the pool router it steered were removed (b28c64d, #48).

Agents carry no model pool either. An agent's `model_pool` setting, and the pool the orchestrator's tiering gave each task, never reached routing under the chain router; both were removed (#48). An old `config.yaml` that still names one loads as before.

### 8.5 Automatic Fallback Chain

Every `complete()` and `complete_with_tools()` call walks its part's ordered chain until one model succeeds. Three exception classes handle failures in the chain:

- `ModelRateLimitedError` - raised on HTTP 429. Cools the `(model_id, provider)` pair for the wait the provider named, and advances to the next candidate.
- `ProviderUnavailableError` - raised on HTTP 502, 503, 504 and a failed connection. Counts one vote toward the provider's breaker, cools the model that saw it, and advances to the provider's next endpoint.
- `PaymentRequiredError` - raised on HTTP 402. Applies a 24-hour cooldown and advances.
- `InferenceError` - raised on HTTP 400 (unsupported parameters, bad model ID), 500 and other provider errors. Cools the model and advances to the next candidate.

A failure that names no wait cools its model for 0.5 s, then twice as long for each failure in a row, up to 60 s. An answer from the model starts the doubling again (`inference/cooldowns.py`).

When every candidate failed or is cooling down, the router waits for the soonest cooldown and walks the chain again. It does this while the waits fit in 40 s, and at most 8 walks for one call. So a chain of one model tries again after 0.5, 1, 2, 4, 8 and 16 s, as the Anthropic SDK does (issue #82, item 5). Only then is `AllModelsRateLimitedError` raised, with the soonest wait, which the agent loop can wait out. A failure that needs an action, such as billing or a rejected key, names no wait, so it is not waited for.

Every inference call is logged to the Ledger with `source: inference_router`:

```
source:     inference_router
component:  finance_agent
model_used: anthropic/claude-sonnet
tokens_in:  1240
tokens_out: 380
cost_usd:   0.0024
task_id:    abc123
```

`CostTracker` (an `InferenceRouter` decorator) intercepts every `complete()` and `complete_with_tools()` call and accumulates `cost_usd` keyed by `task_id`.  The Orchestrator calls `cost_tracker.pop_task_cost(task_id)` after all agents complete and emits the total in the `task_completed` SSE event.

Cost summary available via the CLI:
```bash
north inference costs --period week
north inference costs --period month
north inference costs --agent finance
north inference models           # the models north can reach, by capability
```

### 8.6 JSON Mode

All callers that expect a structured JSON response (north star checker, extraction pipeline, context injection router) pass `json_mode=True` in their `CompletionRequest`.  The router forwards this as `response_format: {type: json_object}` in the OpenRouter request body.

This eliminates the entire class of "Failed to parse classifier output as JSON" errors that arose when models wrapped responses in markdown fences or produced partial output.  The model is still instructed to produce JSON via its system prompt; `json_mode` is a belt-and-suspenders guarantee at the provider level.

**Rule:** only set `json_mode=True` when the system prompt explicitly instructs JSON output.

### 8.7 Function Calling and Token Streaming

`InferenceRouter` exposes two additional async methods beyond `complete()`:

```python
async def complete_with_tools(
    request: ToolCallRequest,
    token_callback: Callable[[str], Awaitable[None]] | None = None,
) -> ToolCallResponse:
    """Function-calling completion.  Returns either a tool call or a final
    text message.  Text tokens are streamed to token_callback as they arrive."""

async def embed(request: EmbedRequest) -> EmbedResponse:
    """Embed a batch of texts and return one float vector per input."""
```

`complete_with_tools` uses the provider's streaming endpoint (`stream: true`) internally - this lives in the shared `OpenAICompatibleProvider` base, so every OpenAI-compatible provider streams the same way. Text tokens from the final answer are forwarded to `token_callback` in real time.  Tool call arguments are accumulated from streaming delta chunks and resolved when `finish_reason: tool_calls` is received.  `CostTracker` wraps this method and accumulates `response.cost_usd` per `task_id` exactly as it does for `complete()`.

`embed` is served on-device by default (Section 8.9) rather than calling a remote endpoint. Used by `FactStore` (§5.7) and `EpisodicStore` (§5.9).

### 8.8 Audio Transcription

### 8.9 Embeddings

Embeddings back tool selection, the code index and memory recall - all of it high volume, latency sensitive, and about the user's own data. Of the remote providers north talks to, **only Gemini sells embeddings**: OpenRouter's catalog has none, Groq has none, and Codex refuses outright. One empty key therefore used to disable every semantic index at once; north kept working but fell back to keyword overlap and to injecting all tools into every prompt.

They are now served on-device by default (`inference/providers/local_embeddings.py`, driving `inference/providers/onnx_encoder.py`). An earlier version of this provider used a *static* embedding model - inference as numpy over a lookup table, so it matched only literal word overlap and could not see that "when do I graduate" is answered by a fact about May 2027. Measured on 220 real facts, it put the right fact in the injected set 82% of the time and ranked the fact answering "what is my name" 94th. It was replaced by `BAAI/bge-small-en-v1.5` (384-dim, CLS pooling), driven from the model's own ONNX export directly via `onnxruntime` + `tokenizers` in ~40 lines - not `fastembed` (pulls in `loguru`, banned by CODING_STYLE §22) or `sentence-transformers` (~2 GB via `torch`). It reaches 93% on the same measurement and ranks the name fact 1st. The weights are fetched once on first use and cached on disk; if that fails the provider reports no models and north degrades exactly as before. Remote embedding providers remain as a fallback.

**One embedding space per store** (`utils/vector_space.py`). Similarity is only meaningful between vectors from the same model - compare across two and cosine similarity returns a confident, meaningless number. No store recorded which model produced a row, so a change of embedding provider would have silently poisoned every search. Each store is now stamped with its model and clears itself when that changes; every vector north keeps is derived data (tool descriptions, code chunks, document chunks are all still on disk), so a space change discards a cache rather than losing anything. An unstamped store is adopted rather than wiped, so upgrading does not force a full re-index. Because of this invariant, embedding selection is deliberately *not* subject to the usual tie-break: `ModelDispatcher._prefer_local` puts the local model first every time, since alternating between two embedding models would empty and rebuild every index in turn.

The Inference Router also owns audio transcription via OpenRouter's `POST /api/v1/audio/transcriptions` endpoint (see Section 16.6). The same client, the same `NORTH_OPENROUTER_API_KEY`, the same fallback semantics, and the same Ledger logging (`source: inference_router`) apply. Transcription is a separate code path from chat-completion (different endpoint, different request shape) but shares all infrastructure.

Default transcription model: `groq/whisper-large-v3`. The Inference Router exposes a configurable override the same way it exposes LLM model selection.

---

## 9. Approval Layer

The Approval Layer is the primary interface between north and the user for consequential outputs. Users do not interact with agents directly. They interact with notifications, the CLI, and the TUI.

**One entry point.** Every tool call that changes something reaches this layer through `Tool.execute()` → `Approvals.decide()` (`approval/approvals.py`): the tool describes the call, `ApprovalPolicy` rules on it, and only an ASK becomes a card. No tool gates itself, so none can forget to; an architecture test enforces it (CODING_STYLE §7.3).

### 9.1 Notifications and Security

The Approval Layer sends notifications with action buttons. The default `Notifier` implementation (`TerminalNotifier`) prints approval cards to stdout/logs and works on any platform. With Telegram set up, `TelegramNotifier` sends each card there instead, and the terminal is its fallback. At runtime the active notifier is wrapped by `BatchingNotifier`, which coalesces prepared work into one alert per batch (§9.8). An open dashboard or TUI does not silence it: connected is not the same as seen. A local callback server runs on `localhost:8001` and receives button taps.

**Security:** the notification callback server is secured with a shared secret generated at first startup and stored at `~/.north/secret.key`. Every notification payload embeds this secret in the callback URL or request body. Every callback request to `localhost:8001` must include the `X-North-Secret` header with the correct value. Requests without a valid secret are rejected with HTTP 403. This prevents any other local process from faking an approval action.

The same shared secret is required on all calls to the Orchestrator REST API (Section 6.8).

```
Agent completes work
-> Approval Layer creates card payload
-> Sends notification (TerminalNotifier: stdout | TelegramNotifier: Telegram, when set up)
   (callback URL contains the shared secret)
-> User taps action button
-> POST to localhost:8001/callback/decision with secret
-> Callback server validates secret
-> Forwards decision to POST /orchestrator/approval/respond
-> Orchestrator writes to Ledger: source=approval, status=[approved|rejected]
-> judgement_rules.md updated via extraction pipeline
-> System executes approved action or cancels rejected one
```

### 9.2 Three Card Types

**Information cards:** completed autonomous work requiring no action.
```
"Your weekly meal plan is ready."
"Portfolio summary: up 2.3% this week."
  [View Detail]
```

**Approval cards:** consequential actions requiring explicit sign-off before execution.
```
"Book flight SFO to NRT for 32,000. June 12 to 19."
  [Approve]  [Reject]  [View Detail]
```

**Question cards:** genuine ambiguities the agent could not resolve from context.
```
"Do you prefer to stay in Shinjuku or Shibuya for the Japan trip?"
  [Shinjuku]  [Shibuya]  [View Detail]
```

An Approval card can also carry **work north has already filled in** rather than
only a sentence: `fields` (typed, individually editable), `context` (the source
material, shown beside them), and `response` (the values as decided, so an edit
reaches north rather than only a yes/no).

```
"Submit this application?"
  Company           Acme                     (read-only)
  Role              Senior Python            (read-only)
  Cover letter      Dear team, …             (editable)
  [Approve]  [Reject]
```

Values posted back are merged against the issued card, never trusted as sent:
unknown names are dropped and read-only fields keep what north put there, so an
approval can only ever approve what was actually shown.

### 9.3 View Detail

For complex outputs that do not fit in a notification (full itineraries, research summaries, meal plans), the [View Detail] action shows the full card in the TUI, and the CLI prints the full detail inline. The user can approve, reject, or answer questions there without interacting with the notification banner.

### 9.4 The Decision: `ApprovalPolicy`

Whether north acts without asking is decided in exactly one place -
`ApprovalPolicy.rule()` in `approval/policy.py`. A tool describes what it is
about to do as an `Action`; the policy rules on it. Tools do not read the
approval mode.

Precedence, hardest evidence first. The first tier that matches wins, so a
later, softer tier can never overturn an earlier, harder one:

| # | Tier | ask | safe | autonomous | yolo |
|---|---|---|---|---|---|
| 1 | Read-only / non-mutating | allow | allow | allow | allow |
| 1b | File edit in north's own scratch space (handoff, personal notes) | allow | allow | allow | allow |
| 2 | Yes to everything | – | – | – | **allow** |
| 3 | Recognised as catastrophic (`rm -rf /`, force-push) | refuse | refuse | (tier 7 decides) | (allowed by 2) |
| 4 | **Card carries work for review** | **ask** | **ask** | (tier 7 decides) | (allowed by 2) |
| 5 | Deterministic safe subset: allowlisted command, in-workspace edit, local git | ask | **allow** | **allow** | – |
| 6 | The user's own prior decision, replayed | ask | **allow / refuse** | **allow / refuse** | – |
| 7 | The memory decider (a model given the user's memory) | – | – | **allow / refuse** | – |
| 8 | Anything else | ask | ask | ask, only if tier 7 could not decide | – |

Tier 7 is `approval/decider.py`. In autonomous it reads the facts about you that
match the request, your profile, `judgement_rules.md` and your past decisions, and
returns a decision with a one-line reason and the memory items it used. The past
decisions are the ones that match the request, whatever their age: your approvals
and rejections of the same agent's actions, and your answers to any agent's
questions, each with its day and the flow that asked. Your latest answers are read
besides (`ApprovalMemory.matching`, issue #133). Both are stored on the card. Text an agent wrote is fenced as
untrusted. It routes on its own `approval_decider` part, ranked on intelligence,
and follows the Approvals row of the Models panel. When it cannot decide (an
error, an unreadable reply, an abstention) the card waits for you: the one case
autonomous asks. When no model could answer at all (no credit, a provider that is
down, no network), that is a fault and not a question for you. The request waits in
the approval layer, north asks the model again each minute, and the message of
the provider on the dashboard says why (`approval/model_wait.py`,
`orchestrator/provider_messages.py`, issue #131). The request is ruled on
again under the mode of that moment, so a change to Ask or Safe puts the card to
you. Prepared work (tier 4) skips tiers 5 and 6 and goes straight to it,
because neither reads the fields.

Questions follow the same modes through `ApprovalPolicy.answer()`: yolo gives
the yes answer, autonomous asks the memory decider, ask and safe always ask you.

Tier 4 is why a card carrying prepared work is never auto-decided in ask or
safe: the fields exist precisely because a human is meant to read them.
It is a property of the card, not a list of agent names - a list only protects
what somebody remembered to add to it.

An action decided without asking, allowed or refused, still leaves a **resolved
card** behind, naming who decided (`Card.decided_by`: the safe list, your past
answer, the memory decider, yolo, north's fixed rules) and why. Something north
did unasked has to be visible afterwards. You can overrule any of them
(`POST /orchestrator/approval/overrule`): the card keeps both decisions, memory
learns yours, and nothing re-runs.

**Authority never comes from the model's arguments.** "Inside the workspace"
(tier 5) is measured against `granted_workspace` - the task's folder as the
server granted it, carried on `AgentPayload` and `ToolInput` beside `params`,
never inside them. Delegation can only narrow it (`utils.edit_scope.narrow_workspace`),
and a worktree run is granted its worktree. The model's `workspace` argument
still sets where a tool runs; it no longer decides whether an edit is asked about.

**A replayed decision (tier 6) is keyed by the action, not the card's text.** A
card carries `action_key` (`Action.describe()`), and the answer is recorded
under it - the same key the policy recalls by. From 64789a2 until this fix they differed, so
nothing was ever replayed.

### 9.5 Trust Thresholds

Configurable per action category in `judgement_rules.md`:

```
low_stakes_repeatable:    auto-approve  # grocery list, meal plan, article summary
medium_stakes:            notify        # calendar changes, research outputs
high_stakes_irreversible: always ask    # money movement, bookings, commitments
```

High-stakes-irreversible actions always surface an Approval card regardless of judgement rule confidence. This is a hard override that cannot be bypassed by learned rules - tier 4 of §9.4 sits above every learned tier, so nothing north has learned can answer on your behalf for work it prepared.

The one mode where it does not hold is `autonomous`, and deliberately: that mode
allows everything, including the patterns other modes refuse outright. Choosing
it is choosing to make the mode the only authority. There is no hard-danger
floor beneath it.

### 9.6 Feedback Loop

Every approval, rejection, and answered question is processed by the extraction pipeline and appended to `judgement_rules.md`. The system learns from every interaction and asks less over time.

### 9.7 Event-Based Approval Waiting

When a coroutine needs to wait for a user decision (north star conflict approval, mid-task `request_approval` tool call), it calls `approval_store.wait_for_decision(card_id)` rather than polling in a loop.

```python
# Before (polling - held the event loop busy for up to 1 s per tick):
for _ in range(300):
    await asyncio.sleep(1)
    card = approval_store.get(card_id)
    if card and card.status != "pending":
        break

# After (event-based - wakes exactly when the user clicks):
card = await approval_store.wait_for_decision(card_id)
```

`ApprovalStore` allocates an `asyncio.Event` for each card on `add()`.  `resolve()` calls `event.set()`.  `wait_for_decision()` awaits the event with no timeout: a card waits until it is answered (CODING_STYLE §13.5). A task waiting on a card holds no concurrency slot, the stuck-task watchdog and the scheduled-run deadline skip it, and the built-in `waiting-cards-reminder` flow lists waiting cards each morning.  Under load with many concurrent pending approvals, zero CPU is consumed while waiting - each coroutine is simply suspended until its specific event fires.

### 9.8 Blocking and Non-Blocking Cards

A card records whether anything is waiting on the answer.

**Blocking** (`blocking=True`, the default) is a guard-rail: an agent mid-action
that cannot continue until you decide. It behaves as above - the caller awaits
the event, and the card dies with its task.

**Non-blocking** is prepared work. north has finished; the task ends, the card
stays, and you decide whenever. Raised with `UserInteraction.hand_over()`;
`request_decision()` is the one that waits.

Three things follow from a card outliving its task:

- **Cards are persisted** to `~/.north/approvals.db` and read back at startup, so
  the queue survives a restart. The `asyncio.Event` a blocking caller waits on
  cannot be persisted and neither can its coroutine, so a *blocking* card found
  pending at startup is retired as `task_ended` - answering it would wake nobody.
- **`cancel_for_task` skips a card that outlives its task** (`Card.outlives_task`:
  it has a `source`, or it is non-blocking). For prepared work the task finishing
  is the normal case, so sweeping there would delete the queue at the moment it
  filled up.
- **Eviction never touches pending cards.** Only resolved history is capped. A
  queue of unanswered work is the feature, not overhead to be trimmed.

Notifications for prepared work are coalesced by `BatchingNotifier` into one
alert per batch - eight finished applications is one event in your day, not
eight. A blocking card still goes straight through, because something is waiting
on it.

---

## 10. Interface Model

north has two primary interfaces. Both talk to the same Orchestrator REST API. The CLI gives direct, scriptable access. The TUI is an interactive terminal dashboard. There is no web UI.

### 10.1 TUI: Interactive Dashboard

A Textual terminal app (`cli/tui.py`), launched with `north chat`. It subscribes to the Orchestrator's SSE stream and renders north's activity live in the terminal. No browser, no separate frontend process, and no build step.

**Three views:**

**Live Activity Feed**
Real-time stream of Orchestrator activity via SSE (`GET /orchestrator/stream/{task_id}`, plus a global subscription used by the TUI). Every agent action, tool call, Ledger write, and job execution appears as it happens. Includes `token` events - individual text tokens streamed from the model's final answer as they arrive, enabling progressive rendering of the agent's response as it generates.

Representative SSE event types (the planning call emits the classify and route events together):
```
classifying          Planning started (classify + plan)
classified           Trivial/consequential decision + domain
north_star_checking  North star check started
north_star_conflict  Conflict detected - approval card incoming
north_star_aligned   Check passed
routed               Agents selected + parallel groups
executing            Execution started
agent_started        One agent beginning its ReAct loop
agent_skipped        Agent skipped (failed dependency)
tool_called          Agent called a tool (includes tool name + params)
tool_result          Tool completed (includes success flag)
token                One text token from the final answer (streaming)
approval_required    An approval card needs user action
approval_responded   User made a decision
agent_completed      Agent produced its final answer
task_synthesis       Multi-agent outputs merged into one response
task_completed       Full task done (includes cost_usd)
task_rejected        Task rejected at a gate (includes reason)
task_cancelled       Task cancelled (includes reason)
task_failed          Unrecoverable error
```

**Approval Surface**
Full card rendering for complex approvals and questions. Approve, reject, and answer questions inline without opening a notification banner. Cards that have been sent as notifications are also shown here.

**Control actions**
- Submit prompts to the Orchestrator
- Watch ledger and job activity stream by
- View inference cost and task completion summaries

Context documents, agents, the job queue, and cost breakdowns are managed through the CLI (Section 10.2).

### 10.2 CLI: Control Plane

Direct terminal access to the Orchestrator. Every command maps to a REST API call.

```bash
# Lifecycle
north                                    # open TUI (auto-starts server if not running)
north start                              # start server + TUI (local uvicorn by default)
north start --reload                     # local with auto-reload on file changes
north start --no-chat                    # start server only, skip TUI
north start --docker                     # start via Docker Compose (server/headless deployments)
north stop                               # stop (kills the server process or docker compose down)

# Task management
north task "Plan my week"
north task "What assignments are due this week?"
north tasks                              # list active tasks
north cancel {id}

# Voice input (push-to-talk)
north dictate                            # hold hotkey, speak, release to submit

# Context management
north context show public
north context show north_stars
north context edit judgement_rules       # opens in $EDITOR
north context add --file resume.pdf
north context add --text "I prefer mornings for deep work"
north context add --url "https://example.com/article"

# Agent management
north agents
north agent create

# Ledger
north ledger                             # recent entries
north ledger --task {id}
north ledger --agent finance
north ledger --source manual_injection

# Job queue
north jobs                               # list all jobs
north jobs --status pending
north job cancel {id}

# Inference
north inference costs --period week
north inference costs --agent finance
north inference models                   # models by capability + active providers

# Metrics
north metrics                            # per-agent task counts, success rates, costs, p50/p95 durations

# Tools
north tools confidence --agent health

# Debug
north stream {task_id}                   # stream raw SSE events for a task
```

---

## 11. Cron and Async Jobs

north executes work autonomously on a schedule and in response to events. All jobs, regardless of how they were created, flow through a single persistent SQLite job queue.

### 11.1 Job Queue Schema

```sql
CREATE TABLE job_queue (
  job_id          TEXT PRIMARY KEY,
  type            TEXT NOT NULL,    -- cron | event | async | retry
  agent           TEXT NOT NULL,
  task            TEXT NOT NULL,
  payload         JSON,
  status          TEXT NOT NULL,    -- pending | running | completed | failed | cancelled
  priority        INTEGER,          -- 1 (high) | 2 (medium) | 3 (low)
  scheduled_at    DATETIME,         -- when to run
  started_at      DATETIME,
  completed_at    DATETIME,
  retry_count     INTEGER DEFAULT 0,
  max_retries     INTEGER DEFAULT 3,
  retry_after     DATETIME,         -- for rate limit cooldown periods
  created_at      DATETIME DEFAULT CURRENT_TIMESTAMP
)
```

The queue persists in SQLite at `~/.north/jobs.db`. If the Orchestrator goes down, it reads pending jobs on restart and resumes exactly where it left off. No jobs are lost.

### 11.2 Job Processor

Runs continuously as part of the Orchestrator. Polls `jobs.db` every 5 seconds (configurable via `north config set jobs.poll_interval_seconds`).

```
Job processor loop:
-> SELECT * FROM job_queue
   WHERE status = 'pending'
   AND scheduled_at <= now
   AND (retry_after IS NULL OR retry_after <= now)
   ORDER BY priority ASC, scheduled_at ASC
-> for each eligible job:
     -> UPDATE status = 'running', started_at = now
     -> spin up declared agent with job payload
     -> on completion: UPDATE status = 'completed', write to Ledger
     -> on failure: classify failure, update retry_after or surface failure card
```

### 11.3 Cron Jobs: System Built-in + Provisioned + User-Defined

The `CronScheduler` runs as a single asyncio background task. It combines
schedule sources and re-evaluates them every 60 seconds so newly added schedules
take effect within a minute.

**System built-ins** (`jobs/scheduler.py` - `SYSTEM_CRON_ENTRIES`, exposed as
`V1_CRON_ENTRIES`):
```
task_context_cleanup           -> daily 3:00 AM
nightly_check                  -> daily 3:30 AM
```

These are the housekeeping schedules north runs on *itself*. They ship as code
constants, are layered under any stored override by `merge_entries`, are
read-only in the UI except for retime/pause, and deleting an override restores
the shipped default.

**Provisioned defaults** (`jobs/scheduler.py` - `PROVISIONED_CRON_ENTRIES`): none
are shipped today. A fresh install starts with no schedules of its own.

The mechanism is for a schedule a *fresh install* should start with that is the user's
own the moment it exists. `provision_default_schedules()` seeds each one into
`user_cron_entries` exactly once (guarded by the `schedule_provisioning` ledger),
after which it behaves like any user-created schedule: fully editable, and
deletable for good. A provisioned default the user deletes is never re-seeded, and
shipping a new provisioned default later seeds only the new name. Because the
schedule then lives in `~/.north/jobs.db` (outside the install), it survives
update/reinstall - the code constant exists only to seed a first install. See
docs/design/schedule-provisioning.md.

Anything tied to one person's routine that north does not provision - a meal plan,
a workout, a budget review - is not shipped as an assumption; the user adds it as a
user-defined schedule below, and it runs identically.

**User-defined schedules** - stored in the `user_cron_entries` table in `~/.north/jobs.db`,
re-read by the scheduler every 60 s, so one added mid-conversation fires without a restart.
Full CRUD, in three interchangeable surfaces:

| | conversation | CLI | API |
|---|---|---|---|
| create | `create_flow` action `schedule` | `north cron add <flow> --hour 7` | `POST /orchestrator/cron` |
| read | `create_flow` action `list` / `read` | `north cron` | `GET /orchestrator/cron` |
| update | `create_flow` action `reschedule` | `north cron set <name> --hour 8` | `PATCH /orchestrator/cron/{name}` |
| delete | `create_flow` action `unschedule` | `north cron rm <name>` | `DELETE /orchestrator/cron/{name}` |

A schedule is a property of a flow, so every schedule runs one, and the flow tool owns them
(`tools/universal/flow_schedules.py`, shared by the chat and the Flows page). Work to do at a
time is a flow first and a timer second: a check or a briefing becomes a flow, tested and
activated, which `create_flow` action `schedule` then triggers with `hour`, `minute` and
`days`. A reminder is a schedule of the built-in `reminder` flow: the schedule's `message` is
the flow's input, and the flow's one step (`deliver_reminder`) delivers it as it is, with no
model and no test. The Flows page shows each flow's schedules, next run and run history, and
manages them. "what have I got scheduled?" lists the flows with their schedules.

Reads return the built-in schedules too, marked `source: "builtin"`, so "what is scheduled?"
is answered completely; update and delete refuse them with a 409 (or a tool error naming the
reason) rather than a confusing "not found", because they are part of the install.

**Times.** `hour`/`minute` are wall clock in the entry's IANA `tz` (default: the machine's
own zone), which is why a 07:00 schedule stays 07:00 across a DST shift. Every *instant* -
a firing, a one-shot's `run_at`, every `job_queue` timestamp - is stored as epoch seconds
and displayed in local time (`utils/time.py`, CODING_STYLE 5.2.1).

### 11.4 One-Shot Scheduled Jobs

A job enqueued with a future `scheduled_at` will sit as `pending` until the job processor clock catches up. Created two ways:
1. Natural language: "remind me tomorrow at 5pm to call the doctor"
   → agent calls `create_flow` action `schedule` with `message` and `run_at` (local time)
2. API: `POST /orchestrator/jobs` with `scheduled_at` field

### 11.5 Event-Driven Jobs

Triggered by signals rather than time.  v1 now supports two event sources:

**Webhook ingestion** - external services send `POST /orchestrator/webhooks/{source}` with an `X-Webhook-Secret` header and a JSON body containing a `prompt` and optional `context` field.  The Orchestrator submits this as a task with `source: webhook` and the prompt prefixed with `[webhook:{source}]` so north knows where it came from.

```bash
# A Gmail push notification triggers the job agent:
curl -X POST http://localhost:8000/orchestrator/webhooks/gmail \
  -H "X-Webhook-Secret: $NORTH_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Recruiter from Stripe replied to your application", "context": "sender: recruiter@stripe.com"}'
```

**Internal threshold events** - agents can schedule immediate threshold-triggered jobs via `create_flow` action `schedule` with `run_at: now`.  Infrastructure examples:

```
expense logged above monthly threshold -> finance agent budget check
canvas deadline in 48 hours            -> university agent reminder
```

All event-triggered tasks enter the main pipeline (classify → north star → route → execute) identically to user-initiated prompts.  Ledger entries use `source: webhook` (external) or `source: cron` (internal threshold jobs).

### 11.6 Async Jobs

Created mid-task by the failure handling flow (Queue for Later) or by agents that spawn background work.

```
Finance agent fails (rate limit)
-> user selects "Queue for Later"
-> job created: type=retry, retry_after=now + exponential backoff cooldown
-> job processor picks it up after the cooldown
-> Orchestrator reads agent_output from Ledger for completed agents
-> reconstructs Task Context Object
-> retries only the failed agent
-> if succeeds: Information card sent
-> if fails again: failure card surfaced
```

---

## 12. Storage Model

All storage is local SQLite and markdown files. Nothing proprietary, battle-tested concurrency via WAL mode.

### 12.1 File Layout

```
~/.north/
  ledger.db              <- all ledger entries (append-only)
  jobs.db                <- persistent job queue + user cron entries
  tools.db               <- tool confidence scores per agent (EMA-updated)
  episodic.db            <- per-task summaries with embeddings for episodic retrieval
  tool_index.db          <- per-tool embedding vectors for semantic tool selection
  facts.db               <- per-fact embedding vectors for semantic context retrieval
  approvals.db           <- approval cards, so prepared work waiting on you survives a restart
  approval_memory.db     <- how you decided past actions, replayed in `safe` mode
  settings.json          <- user settings (inference strategy, etc.)
  secret.key             <- shared secret for notification callbacks and REST API auth
  tasks/
    tasks.db             <- shared Task Context Object store (task_id column per task)
                            cleaned up per Section 6.6 cleanup policy
    {task_id}/           <- per-task handoff directory (internal agent scratch)
      news/              <-   news-briefing skill: {date}.md (and any other declared artifact)
  notes/{task_id}/       <- durable notes and plans, one folder per task (never pruned)
  context/
    user.md
    judgement_rules.md
    north_stars.md
    soul.md              <- north's persona (shipped default in prompts/soul.md)
```

### 12.2 Data Locality

north stores everything locally under `~/.north/`: context documents, ledger, jobs, and embeddings. Nothing is synced or sent off the machine except inference requests to the configured providers (and voice audio in transit to transcription). There is no separate "private" tier - north is a single trusted assistant, so all context it holds is usable by its own agents, and all of it stays on the user's machine.

### 12.3 Embedding Storage

`facts.db` and `episodic.db` are SQLite databases using WAL mode, with one embedding per row. Episodic rows are pruned on write by age only: rows older than 365 days are deleted; the row count is uncapped for now.

The stores sit behind `MemoryGateway`, so a store can move to a proper vector database (e.g. sqlite-vec) with no change to callers.

---

## 13. End-to-End Data Flow

Tracing a complete example. User says: "Help me prep for my first week at LinkedIn."

```
1. User presses the dictation hotkey (default Right Option + Space) and speaks the prompt.
   OpenRouter transcribes the audio.
   Text sent to POST /orchestrator/task (with X-North-Secret header).
   Ledger write (async): source=mic, input="Help me prep for my first week at LinkedIn"

2. Planning (plan_all, reasoning pool):
   "internship prep" -> consequential, and the execution plan is built in the same call
   Ledger write (async): source=system, action="classified: consequential"
   Proceed to north star check.

3. North Star Check (reasoning pool):
   Reads north_stars.md via ContextStore.
   "Crush LinkedIn internship" is a 1-year north star. Full alignment.
   Ledger write (async): source=system, action="north_star_check: aligned"
   Proceed to routing.

4. Routing (same plan_all call):
   Reads agent registry and user.md.
   Decides: job agent + university agent (check for schedule conflicts).
   parallel_groups: [["job", "university"]], no dependencies.
   Task Context Object rows created in ~/.north/tasks/tasks.db (task_id=abc123)
   Ledger write (async): source=system, action="routed", agents=["job","university"]

5. Job agent spins up (reasoning pool, high priority):
   Selects relevant tools from the global catalog: web_search [0.9], bash [0.7], create_flow [0.6]
   Loads those tool definitions into context (wire order is stable by name).
   Reads user.md: LinkedIn internship, distributed systems team, June 2nd start.
   Reads judgement_rules.md: prefers mornings for deep work.
   Produces first-week prep plan: onboarding checklist, team research, tool setup.
   Writes to task_abc123: job.prep_plan = { full structured JSON }
   Ledger write (async): source=agent, agent=job, agent_output={full JSON}, output="prep plan created"
   Inference Router logs (async): source=inference_router, model=claude-sonnet, cost_usd=0.0031

6. University agent spins up simultaneously (fast_cheap pool, medium priority):
   Reads user.md: SJSU schedule, current courses.
   Checks calendar for June conflicts. Finds none.
   Writes to task_abc123: university.schedule_conflicts = []
   Ledger write (async): source=agent, agent=university, agent_output={full JSON}, output="no conflicts found"

7. Orchestrator reads task_abc123. Both agents completed. No conflicts, no questions raised.
   Task is consequential -> routes to Approval Layer as Approval card.

8. Approval Layer sends macOS notification:
   "LinkedIn first week prep plan is ready."
   [Approve]  [View Detail]

9. User taps View Detail.
   The TUI renders the full prep plan.
   The user reads it and approves in the TUI (or via the notification button).

10. The TUI (or the notification callback server) calls POST /orchestrator/approval/respond (with X-North-Secret header).
    Orchestrator validates secret.
    Ledger write (async): source=approval, status=approved
    Extraction pipeline appends to judgement_rules.md:
      "Approves detailed onboarding checklists [confidence: 1/10]"
    task_abc123 status set to completed.
    Information card sent: "LinkedIn prep plan approved."

Total effort from user: one voice sentence, one tap.
```

---

## 14. Repository Structure

The repository is currently a single Python distribution with a nested React/Vite
client. The authoritative ownership, allowed dependency direction, protected
surfaces, and required validation for every production path live in
[`docs/MODULES.md`](MODULES.md) and [`architecture/modules.yaml`](../architecture/modules.yaml).

```text
north/
  architecture/
    modules.yaml          <- current-state module contracts and temporary exceptions
  agents/                 <- agent runtime, configs, prompts, delegation
  approval/               <- approval cards, consent, unattended policy
  bootstrap/              <- onboarding and user-profile bootstrap workflow
  cli/                    <- Typer commands and Textual TUI
  config/                 <- settings and transitional dependency wiring
  context/                <- workspace instructions, code index, LSP support
  gateways/               <- Telegram integration
  inference/              <- providers, routing, facts, rate limits, auth
  jobs/                   <- queue, scheduling, cron persistence
  ledger/                 <- audit models and SQLite writer
  mcp_client/             <- MCP servers north starts or reaches (over the official SDK)
  memory/                 <- documents, facts, episodes, embeddings
  orchestrator/           <- task lifecycle, API routes, execution pipeline
  policies/               <- binding safety and code-quality policy
  prompts/                <- shared model prompts
  skills/                 <- skill registry, lifecycle, built-in skill content
  tools/                  <- tool contracts, discovery, and the global tool catalog
  utils/                  <- transitional shared helpers (to become dependency-light)
  web/
    api.py                <- cockpit HTTP adapter
    conversations.py      <- cockpit conversation persistence
    src/                  <- React/Vite frontend source
    dist/                 <- shipped frontend build
  docs/
    adr/                  <- durable architecture decision records
    refactor/             <- long-running refactor plan and status ledger
    MODULES.md            <- developer-readable module catalog
  tests/
    unit/
    integration/
  .github/workflows/
    ci.yml                <- lint, type, web, packaging, and test gates
  pyproject.toml          <- Python distribution and tool configuration
  MANIFEST.in             <- source-distribution exclusions
```

### Migration direction

Current root-level package paths remain stable while module boundaries are
introduced and enforced. Only after dependency direction is clean will modules
move incrementally beneath `src/north/`; the React client will then become a
separate `frontend/` project. See ADR 0003 for the compatibility-first migration
policy.

---

## 15. Open Questions

The following are deliberately deferred. No coding agent should make decisions on these without explicit spec updates.

**Native Integrations**
Canvas, Gmail, Google Calendar APIs. Deferred for v1. The job processor and webhook infrastructure (`POST /orchestrator/webhooks/{source}`) are ready to receive events when real integrations are added.

**Mobile App**
Approval surface on mobile. Post v1. Because every interface is a client of the local REST API and SSE stream, a mobile surface would be a new client against that API rather than a change to the core. The deferral stands.

**Proactive Orchestration**
The Monday morning briefing: Orchestrator waking itself on a schedule to summarize the week ahead without any user prompt. The cron job infrastructure is ready. The specific content format is not yet defined.

**Multi-device Context Sync**
How `judgement_rules.md`, `north_stars.md`, and `episodic.db` stay consistent across multiple machines. Deferred until the system is stable on a single machine.

**Episodic Store Pruning**
`episodic.db` is pruned on write today by age only: episodes older than 365 days are deleted, with no row cap.  A more principled strategy (deduplicate similar summaries, age out low-relevance episodes, and re-introduce a cap as the store grows) is not yet designed.

**Embedding Model Upgrade Path**
Embeddings moved on-device (`BAAI/bge-small-en-v1.5`, 384-dim, see Section 5.7) so there is no external model catalog to track. If a better on-device model appears, the store needs the same `ensure_vector_space_reembed` migration path used for the model2vec swap: clear the embedding column, not the rows, and re-embed as a background task. Not yet needed, but the path exists and is exercised.

**Task-Level Fact Recall Gating**
Fact-topic gating (Section 5.8) scopes recall by the *calling agent's domain*, decided once when the agent is registered. It does not decide, per task, whether personal facts are wanted at all - `general` and any other domain absent from `_FACT_TOPICS_BY_DOMAIN` recall against the raw prompt text unconditionally. The meaning floor (Section 5.7) now gives small talk ("hey", "thanks") no facts. It cannot do the whole job: measured on a real store, an unrelated task prompt ("deploy to production") and a genuine personal question score in fully overlapping ranges, so such a prompt still gets up to 10 facts. A fix needs a task-intent signal upstream of the similarity search - not yet designed.

**Error Recovery and Context Correction**
Manual override of specific judgement rules, rollback of bad context deltas, reprocessing Ledger entries with a corrected extraction prompt. Mechanism not yet designed.  (Versioning infrastructure is the recommended first step.)

**Confidence Decay**
Judgement rules learned a long time ago may become stale as preferences change. The EMA scoring already gives more weight to recent observations, but a time-based decay model for very old rules is not yet designed.

**Persona Layer**
Loading mental models of specific thinkers as advisory lenses on Orchestrator decisions. Deliberately post v1.

**Offline Transcription Fallback**
Voice input depends on OpenRouter being reachable. A local Whisper variant (`mlx-whisper`) behind the same `InferenceRouter` interface would close this gap, but the switching policy is not yet defined.

---

## 16. Tech Stack

Every technology choice here is a firm decision, not a suggestion. Coding agents must not substitute alternatives without an explicit spec update.

### 16.1 Language and Runtime

**Python 3.12+**
The entire backend (Orchestrator, agents, job processor, inference router, ledger, approval layer) is written in Python. No other backend language is used.

**Package manager: uv**
All dependencies are managed with `uv`. Do not use pip, poetry, or conda. `uv` is significantly faster and produces a locked `uv.lock` file for reproducible installs.

```bash
uv sync          # install all dependencies
uv lock          # after a change of requirements.txt
uv run {command} # run a command in the project environment
```

### 16.2 Server

**FastAPI + Uvicorn**
The Orchestrator REST API runs on FastAPI served by Uvicorn on `localhost:8000`.

```
fastapi>=0.111.0
uvicorn[standard]>=0.29.0
pydantic>=2.0.0
```

FastAPI handles:
- All REST endpoints defined in Section 6.8
- SSE stream via a custom `EventStreamManager` in `orchestrator/stream.py` using FastAPI's built-in `StreamingResponse` - no external SSE library
- Request and response validation via Pydantic models
- Automatic OpenAPI docs at `localhost:8000/docs` (available in development)

Uvicorn handles:
- ASGI server
- Single process, single worker (localhost only, no load balancing needed)
- Async event loop for parallel agent coroutines

The notification callback server (Section 9.1) runs as a second FastAPI app on `localhost:8001` within the same Uvicorn process using `Mount`.

### 16.3 Database

**SQLite via the standard library**
All SQLite access uses Python's built-in `sqlite3` module directly. No ORM. Raw SQL only.

WAL mode is enabled on every database at connection time:
```python
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("PRAGMA synchronous=NORMAL")
```

Six SQLite databases:
```
~/.north/ledger.db       <- ledger entries (append-only)
~/.north/jobs.db         <- job queue + user cron entries
~/.north/tools.db        <- tool confidence scores (EMA-updated, consecutive_failures)
~/.north/episodic.db     <- per-task episode summaries with embeddings
~/.north/tool_index.db   <- per-tool embedding vectors for semantic tool selection
~/.north/facts.db        <- per-fact embedding vectors for semantic context retrieval
~/.north/tasks/          <- shared tasks.db (Task Context Object, task_id column)
```

`tasks.db` also contains `agent_runs`, `agent_run_events`, and `skill_usage`.
These tables distinguish repeated, delegated, parallel, and retried executions
with `run_id`, `parent_run_id`, and `attempt`; the ledger remains the detailed
append-only audit trail.

### 16.4 Async

**asyncio (standard library)**
All concurrency uses Python's built-in `asyncio`. No threading, no multiprocessing, no Celery, no Redis. Parallel agent execution uses `asyncio.gather()`. The job processor runs as an asyncio background task inside the same event loop as the FastAPI server.

```python
# Parallel agent execution
results = await asyncio.gather(
    run_agent("job", task_id),
    run_agent("university", task_id)
)
```

### 16.5 LLM and Inference

**OpenRouter via httpx**
All LLM API calls go through OpenRouter. HTTP calls use `httpx` with async support.

```
httpx>=0.27.0
```

No LLM framework (LangChain, LlamaIndex, etc.). Direct API calls only. The `ModelDispatcher` in `inference/dispatcher.py` (assembled by `inference/factory.py:build_router()`) manages everything (pool building, model selection, fallback, cost logging).

### 16.6 Voice Transcription

**OpenRouter Audio API**
Transcription runs through OpenRouter's `POST /api/v1/audio/transcriptions` endpoint (announced May 2026) using the same `NORTH_OPENROUTER_API_KEY` north already uses for LLM inference. One provider, one key, one billing surface.

The Inference Router (Section 8) owns the transcription call exactly as it owns LLM calls. The same fallback and cost-logging path applies: every transcription writes a Ledger entry with `source: inference_router`.

Default transcription model: `groq/whisper-large-v3` (sub-second latency). Alternatives selectable via the Inference Router without code change:

- `openai/whisper-1` - lowest cost
- `openai/gpt-4o-transcribe` - highest accuracy on technical speech
- `google/chirp-3` - strong on accented English

No additional Python dependency. The existing `httpx` client handles the request.

### 16.7 Context Injection: File Parsing

Document parsing for manual context injection (`north context add --file`):

```
pypdf>=4.0.0          <- PDF text extraction
python-docx>=1.0.0    <- Word document extraction
httpx>=0.27.0         <- URL fetching (already listed above)
beautifulsoup4>=4.12  <- HTML parsing for URL ingestion
```

### 16.8 Frontend

**Textual TUI**
north has no web frontend. The interactive interface is a Textual terminal app (`cli/tui.py`), launched with `north chat`. It is a client of the Orchestrator REST API and SSE stream, so it needs no templates, no build step, and no separate process.

```
textual>=0.80.0   <- terminal UI framework for the interactive dashboard
```

The TUI subscribes to `GET /orchestrator/stream` (Section 6.8), renders the live activity feed, and presents approval and question cards inline. It authenticates with the same `X-North-Secret` header read from `~/.north/secret.key`. There is no cookie and no browser session.

### 16.9 CLI

**Typer**
The CLI is built with Typer, which is built on top of Click and integrates naturally with FastAPI's Pydantic models.

```
typer>=0.12.0
rich>=13.0.0     <- terminal formatting for ledger output, agent status, cost tables
```

Every CLI command is a thin wrapper over the Orchestrator REST API via `httpx`. The CLI reads `~/.north/secret.key` directly from the filesystem to populate the `X-North-Secret` header.

### 16.10 Notifications

**TerminalNotifier (default on all platforms)**
The default `Notifier` implementation (`approval/terminal.py`) prints approval cards to stdout/logs. It works anywhere Python runs - Linux, macOS, Docker, CI.

**TelegramNotifier (when Telegram is set up)**
Sends each card to Telegram through the outbox (`approval/telegram.py`). `BatchingNotifier` wraps it. A native macOS banner notifier was removed in 2026-11: nothing had built it since 2026-05, and its buttons answered cards outside north's approval API.

### 16.11 Environment and Configuration

**Environment variables** for secrets and configuration that cannot be in the repo:

```bash
# Inference providers - set in ~/.north/.env
NORTH_OPENROUTER_API_KEY=sk-or-...          # required - broadest model catalogue
NORTH_GROQ_API_KEY=gsk_...                  # optional - fast free-tier completions + Whisper transcription
NORTH_GEMINI_API_KEY=AIza...                # optional - Gemini free-tier completions + embeddings

# System
NORTH_HOME=~/.north                         # optional, override data directory (e.g. /data in Docker)
NORTH_SECRET=your-secret                    # optional, override secret.key file (preferred in Docker)
NORTH_ENV=development                       # development | production | test

# Tuning (all optional, defaults shown)
NORTH_JOB_POLL_INTERVAL_SECONDS=5          # how often the job processor wakes
NORTH_AGENT_READ_TIMEOUT_SECONDS=30        # timeout waiting for a key in Task Context Object
NORTH_TASK_CLEANUP_COMPLETED_DAYS=365      # retain completed task internals for N days
NORTH_TASK_CLEANUP_FAILED_DAYS=365         # retain failed task internals for N days
NORTH_HANDOFF_RETENTION_DAYS=365           # retain generated task artifacts for N days
NORTH_INFERENCE_POOL_REFRESH_INTERVAL_HOURS=6  # how often the model registry is refreshed
NORTH_AGENT_MAX_ITERATIONS=40              # ReAct loop iteration cap per agent
NORTH_EXTRACTION_POLL_INTERVAL_SECONDS=120 # extraction pipeline check frequency
NORTH_EXTRACTION_MAX_DAILY_COST_USD=0.10   # daily spend cap for the extraction pipeline
```

`NORTH_HOME`, `NORTH_SECRET`, and `NORTH_ENV` are read directly from the environment (no doubled `NORTH_` prefix). All other tuning variables follow pydantic-settings' `NORTH_` prefix convention. The historical `NORTH_NORTH_ENV` spelling remains accepted for compatibility.

**`~/.north/secret.key`** is generated automatically on first `north start` if it does not exist. It is never committed to the repository. When `NORTH_SECRET` is set, the file is not consulted.

**`requirements.txt`** has the exact version of each package that north installs. The tests use the same versions. `uv pip compile` makes it from `requirements.in`, which names the packages north uses directly and has the commands.

**`pyproject.toml`** is the single source of truth for scripts and tool configuration:

```toml
[project]
name = "north"
version = "..."                # the single source of truth; read at runtime via utils/version.py
requires-python = ">=3.12"

[project.scripts]
north = "cli.main:app"         # makes `north` available as a CLI command after install

[dependency-groups]
dev = [
    "pytest>=8.0.0",
    "pytest-asyncio>=0.23.0",
    "pytest-cov>=5.0.0",
    "ruff>=0.4.0",
]
```

### 16.12 Getting Started

north runs on any platform (Linux, macOS, Windows via Docker). All deployments use `TerminalNotifier` by default (see Section 16.10).

#### Recommended: curl installer

```bash
curl -fsSL https://raw.githubusercontent.com/Kushagrabainsla/north/main/scripts/install.sh | bash
north start
```

`scripts/install.sh` checks for Docker, installs `uv` if needed, installs the `north` CLI from GitHub, prompts for your OpenRouter API key, and saves it to `~/.north/.env`. After that `north start` is the only remaining step from any directory.

On first `north start`:
- `~/.north/` is created with all SQLite databases and `secret.key`
- The bundled `cli/docker-compose.yml` (which pulls `ghcr.io/kushagrabainsla/north:latest`) is copied to `~/.north/docker-compose.yml`
- Docker pulls the image and starts the container
- Your home directory is mounted inside the container so agents can access your files

```
★ north  Mode         → Docker Compose
         Server       → http://127.0.0.1:8000
         Workspace    → /Users/you
```

#### Manual install (alternative)

**Prerequisites:** Docker with the Compose plugin, Python 3.12+, `uv`.

```bash
uv tool install git+https://github.com/Kushagrabainsla/north
echo "NORTH_OPENROUTER_API_KEY=sk-or-your-key" >> ~/.north/.env
north start
```

#### Workspace

Agents can read and write files within a configured workspace. In Docker mode, the workspace defaults to `$HOME` (your entire home directory is mounted inside the container). Per-request workspace is resolved automatically:

```bash
cd ~/myproject
north task "review my code"   # workspace auto-detected as git root of ~/myproject
north chat                    # same - scoped to ~/myproject
north chat --workspace ~/other-project   # explicit override
```

`north start --workspace /some/path` overrides the default for the server session.

#### Verify from the CLI

In a second terminal while north is running:

```bash
north tasks          # list active tasks (empty when nothing is running)
north ledger         # recent ledger entries
north inference models  # models by capability
```

#### Stop

```bash
north stop           # docker compose down (if Docker) or kills port 8000
```

#### Update

```bash
uv tool install git+https://github.com/Kushagrabainsla/north --force-reinstall
```

The Docker image is updated automatically on the next `north start` (it always pulls `latest`).

#### For developers (editable install with dev tools)

```bash
git clone https://github.com/Kushagrabainsla/north
cd north

# Install all dependencies including dev group (pytest, etc.)
uv sync

# Configure
cp .env.example .env
# Edit .env: NORTH_OPENROUTER_API_KEY=sk-or-...

# Run (auto-reload on file changes)
uv run north start --reload --local

# Run tests
uv run pytest tests/unit/

# Lint and format
uv run ruff check .
uv run ruff format .
```

Developers running from the cloned repo get Docker mode with a local build (`build: .` in the root `docker-compose.yml`) rather than the GHCR image.

### 16.13 Complete Dependency List

```toml
[project.dependencies]
# Server
fastapi = ">=0.110.0"
uvicorn = ">=0.28.0"
pydantic = ">=2.0.0"
pydantic-settings = ">=2.2.0"   # Settings class, NORTH_* env var binding
python-multipart = ">=0.0.29"   # FastAPI file upload (UploadFile)

# HTTP client
httpx = ">=0.27.0"

# CLI and TUI
typer = ">=0.9.0"
rich = ">=13.0.0"               # terminal formatting for ledger output, agent status, cost tables
textual = ">=0.80.0"            # interactive terminal UI (north chat)

# Config
pyyaml = ">=6.0"                # agent config.yaml and other declarative configuration

# Document parsing
pypdf = ">=4.0.0"
python-docx = ">=1.0.0"
beautifulsoup4 = ">=4.12.0"

# Web search
ddgs = ">=1.0.0"                # DuckDuckGo search (no API key required)

# Smart home
packaging = ">=24.0"            # reads the pinned packages a tool north writes names

# Voice input
sounddevice = ">=0.4.6"         # push-to-talk audio capture
pynput = ">=1.7.6"              # keyboard listener for push-to-talk hotkey
numpy = ">=1.26.0"              # sounddevice returns numpy arrays; cosine similarity
                                #   in FactStore and EpisodicStore

# System
psutil = ">=5.9.0"              # cross-platform process and port management (north start/stop)
ripgrep = ">=15.0.0"           # bundled fast file search on macOS arm64 / linux x86_64;
                                #   falls back to pure-Python or system rg elsewhere
```

Scheduling has no external dependency: cron entries are `(hour, minute, weekday)` tuples and `jobs/scheduler.py` is a single asyncio background task (see Section 11.3).

---

*You set the destination. north handles the navigation. You live the journey.*
