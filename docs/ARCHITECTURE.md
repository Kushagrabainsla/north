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

> **See also:** [TECHNICAL_FEATURES.md](TECHNICAL_FEATURES.md) explains the most interesting engineering decisions. [MODULES.md](MODULES.md) lists each package, with a link to its README. What changed in each release is in [CHANGELOG.md](../CHANGELOG.md).

---

## 1. Vision

Most of what we call work in daily life is not real thinking. It is coordination overhead. Planning a week, tracking finances, managing academic deadlines, preparing for an internship: none of this requires you specifically. It just requires context about you.

north is a personal AI operating system that runs continuously in the background. You give it a north star (what you want to achieve, who you want to become) and it handles the operational work across every domain of your life. You review, approve, and enjoy the output. The cognitive load of coordination disappears.

**Core principle:** You should spend your time thinking, deciding, and experiencing, not managing. north manages so you do not have to.

---

## 2. System Overview

A request goes from an interface to the orchestrator, which runs it on north, the one agent. Every change north wants to make goes through the approval layer. The ledger records what happened, and memory learns from it.

Work runs in one way. A chat request is a run with one free agent step. A flow is a run with ordered steps. A schedule's firing and a webhook make the same kind of run. The orchestrator owns the lifecycle of every run (Section 6.5).

```
        Dashboard · Terminal (TUI and CLI) · Voice · Schedules · Webhooks
                                   |
                                   v
+------------------------------------------------------------------------+
|  ORCHESTRATOR        one lifecycle for every run: chat task or flow run  |
|                      goal check, only when the ask acts outside north    |
+------------------------------------------------------------------------+
                                   |
                                   v
+------------------------------------------------------------------------+
|  NORTH               one agent, one ReAct loop                          |
|    reads: memory, skills          calls: tools, flows, MCP servers,     |
|                                          Claude Code / Codex for code   |
+------------------------------------------------------------------------+
                                   |  every call that changes something
                                   v
+------------------------------------------------------------------------+
|  APPROVAL LAYER      runs it, refuses it, or shows you a card           |
+------------------------------------------------------------------------+
                                   |
                                   v
                          The change is made

  LEDGER   every step is recorded here, and never blocks the work above
  MEMORY   facts, task notes and documents, learned from the ledger when a task ends
```

**Data flow:** a request goes straight to the orchestrator. The ledger is not in the request path: each part writes to it as a side effect. Memory reads the ledger when a task ends (Section 5.4), and north reads memory at the start of each run.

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

All input is given on purpose. Nothing is captured in the background.

| Input | How |
|---|---|
| Dashboard | `north web`, in a session |
| Terminal | `north` (the TUI), or `north task "..."` |
| Voice | `north dictate`: hold the hotkey, speak, release |
| Schedule | A flow whose time has come (Section 11.3) |
| Webhook | `POST /orchestrator/webhooks/{source}` (Section 11.5) |

### 3.1 Voice

`north dictate` records while the hotkey is held (default `right_alt+space`, set with `--hotkey`) and sends the audio to `POST /orchestrator/transcribe`. A connected provider that can transcribe turns it into text (Section 8.8), and the text runs as a task. There is no wake word and no open microphone. The audio leaves the computer; there is no local transcription yet.

### 3.2 Out of scope

Screen capture in the background, ambient recording and wake words. North takes a screenshot or a photo only as a tool call in a task.

---

## 4. The Ledger

The Ledger is the system's complete, permanent audit trail. Every event that happens in north (whether triggered by the user, a schedule or north itself) writes an entry to the Ledger asynchronously. The Ledger write never blocks the main request path. Detailed rows are kept for 365 days; each task's final answer is kept for good.

### 4.1 Purpose

The Ledger serves three jobs simultaneously:

1. **Audit trail:** complete history of everything north did and why
2. **Task history:** the status, cost and final answer of every task
3. **Context source:** the extraction pipeline reads the Ledger to build and update the Context Layer

### 4.2 Schema

```sql
CREATE TABLE ledger (
  id              TEXT PRIMARY KEY,
  timestamp       DATETIME NOT NULL,
  source          TEXT NOT NULL,
    -- full enum defined in Section 4.3
  task_id         TEXT,              -- links to a task if part of one
  run_id          TEXT,              -- the agent run that wrote it, with parent_run_id and attempt
  parent_run_id   TEXT,
  attempt         INTEGER,
  agent           TEXT,              -- which agent wrote this entry (if applicable)
  input           TEXT,              -- what triggered this event
  action          TEXT,              -- what the system did
  output          TEXT,              -- human-readable result, for display
  agent_output    JSON,              -- the full structured result
  tools_used      JSON,              -- list of tools called during this event
  model_used      TEXT,              -- which LLM was used
  tokens_in       INTEGER,
  tokens_out      INTEGER,
  cached_tokens   INTEGER,           -- prompt tokens served from the provider's cache; NULL: not reported
  cache_missed_tokens INTEGER,
  cache_miss_count INTEGER,
  cost_usd        REAL,
  duration_ms     INTEGER,           -- wall-clock duration of the event in milliseconds
  error_type      TEXT,              -- stable tag from classify_error() (Section 6.6)
  status          TEXT,              -- completed | pending | failed | approved | rejected | cancelled | awaiting_input
  created_at      DATETIME DEFAULT CURRENT_TIMESTAMP
)
```

**Two output fields are intentional.** `output` is the readable result that the interfaces show. `agent_output` is the full structured result of the run.

### 4.3 Source Field: Complete Enum

The `source` field must be exactly one of the following values. All writers across the entire codebase must use these exact strings. No other values are valid.

```
prompt              user typed a prompt (dashboard, terminal)
mic                 user spoke, and the audio was transcribed
cron                job triggered by the cron scheduler
agent               an agent writing its own completion entry
async               an async or retry job triggered by the job processor
system              internal events (startup, shutdown, config changes, goal checks,
                    task endings, what memory learned, tool confidence)
manual_injection    user fed context via file, text, or URL
inference_router    inference cost and model usage logging per API call
approval            user approved, rejected, or answered a question card
clarification       the user's answer to an ask_user question (learnable)
webhook             task triggered by an external service via POST /orchestrator/webhooks/{source}
flow                the start of a flow run that is a task of its own (its name), and
                    a step that failed its checks and runs again. Its other lifecycle
                    rows have source system, as a chat task's do. Task notes ignore it
```

### 4.4 Write Rules

- North's run writes its own entry when it ends (source: agent).
- The orchestrator writes the goal check and how the task ended (source: system).
- Each model call writes one `inference_call` row (source: inference_router). Add up costs and tokens from these rows only: other rows repeat them as a summary.
- The approval layer writes each approval, rejection and answer (source: approval or clarification).
- Entries are never changed. Only the nightly cleanup deletes old ones (Section 6.5).
- Writes never block the work.

### 4.5 Granularity

One entry per agent run, not one per task. A task that was retried, or a flow with several steps, has several runs, told apart by `run_id`, `parent_run_id` and `attempt`.

---

## 5. Context Layer

The Context Layer is a structured, persistent model of the user: goals, preferences, constraints, decision patterns, and north stars. North reads it at the start of every run. It starts empty and grows from use. Setup can also read your own files once, if you start it (`bootstrap/`).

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

`SQLiteContextStore` is the one implementation.

### 5.3 The Documents

#### user.md
Facts about the user, available to all agents. Goals, preferences, schedule patterns, dietary habits, risk appetite, professional background, the people they work with. Updated continuously by the extraction pipeline. Each fact can carry the days it is true from and until; one whose last day has passed stays on record but no longer reaches prompts, and recalled facts say when they hold. north is a single, trusted assistant, so there is no separate "private" tier: anything shared with north is usable by north.

**The core card.** A task does not get all of `user.md` (9,000-12,000 characters on one install). It gets the core card (`core_card` in `memory/profile.py`): the title, Identity, Preferences, User, North stars and Judgement rules. In 47 judged tasks the sections used were User 8 times, Judgement rules 5, Identity 2, North stars 2 and Jobs 1; Education, Projects, Skills, Schedule, Health and Finances were used 0 times. The other topics reach a task through the search when its prompt matches them, and through the `search_memory` tool. This is the pattern of Letta's core memory blocks and Anthropic's just-in-time context: a small block that is always visible, and a search for the rest. The Memory page still shows all of `user.md`.

#### judgement_rules.md
How you decide, in plain lines. North adds a line when it learns a rule from your own messages and answers, and you can edit the document on the Memory page.

```
- Take a higher risk on small cap tech
- Never approve anything over 50,000 without a breakdown
- Prefer morning workouts, before 9am
```

In autonomous mode the memory decider reads the whole document (Section 9.4). A line is something it weighs. A rule that code enforces is made from your answer to a card, and is kept in the approval layer.

#### north_stars.md
Your goals, for any time horizon. A task that acts outside north is checked against this document first (Section 6.3).

```
Lifetime:   Financial independence, meaningful technical work at scale
5-year:     Principal or Staff engineer at a top infrastructure company
1-year:     Crush LinkedIn internship, publish ML research paper
3-month:    Ship north v1, complete CS271 with strong grade
This week:  Finish architecture spec, start Phase 2 of hallucination project
```

When two north stars conflict, the Orchestrator surfaces the tension to the user rather than resolving it silently.

#### soul.md
north's persona: its voice, values, curiosity, and sense of humour. Unlike the other documents - which describe the *user* - `soul.md` describes *north itself*. It is read by `MemoryGateway.read_persona()` and injected as a stable preamble into north's system prompt, so north keeps one consistent character across every task. A shipped default lives in `resources/prompts/soul.md`. Your own version, from the Memory page or `north context edit soul`, replaces it.

### 5.4 Extraction Pipeline

When a task ends, the pipeline reads the Ledger from its bookmark to the end and asks one question about each of the user's own messages: what does this tell me that is new, meaningful, and durable about this person? Every such fact in a message is kept, each on its own. It learns only from exchanges that are over. A message whose task is still running stops the read there until that task ends, and a cancelled task's messages are dropped. A task with no ending after a day was cut off, so its messages count. The Memory page shows how many messages are still unread.

Everything you send north is sent on purpose, so most of it is worth reading. The extraction pipeline uses a cheap, fast model and writes through the memory gateway: a fact about the user with `add_fact`, a rule or goal with `append_document`. Every write is logged to the Ledger with `source: system`.

```
New Ledger entry (source: mic):
  "I always prefer window seats, book one for my next trip"

Extraction pipeline:
  -> a rule about how the user decides
  -> appends to judgement_rules.md:
       "Always prefer a window seat on flights"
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

The Orchestrator sits between the interfaces and the agent. It receives a task, checks it against your goals when it acts outside north, runs it on north, and handles failure. It is also the one lifecycle of every run, a flow run included (Section 6.5).

### 6.1 Request Flow

Every task goes straight to north. There is no planner: one used to classify every task and pick an agent with a model call, about 4 seconds in front of every answer (median of 75 real tasks, up to 12), to choose the one agent there was.

```
Input arrives (dashboard, terminal, a schedule, a webhook)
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

### 6.2 Which tasks are checked

`task_intent.is_consequential` reads the ask's words, with no model call. Questions, lookups, summaries and plans run straight away. An ask that sends, applies, buys, deletes, or creates north's own flows, skills and tools is checked against your goals first. The changes themselves still go through the approval layer.

### 6.3 North Star Check

One model call reads `north_stars.md` and says whether the task fits your goals.

- **It fits:** the task runs.
- **It conflicts:** north shows a card with the conflict, and nothing runs until you decide.
- **The check could not run** (no model, an unreadable reply): the task runs, and the ledger records that it was not checked.

```
"You asked to book a weekend trip. This falls during your north sprint week
(3-month goal: Ship north v1). Do you want to proceed?"
  [Proceed anyway]  [Cancel]
```

### 6.4 One run at a time, and messages in the middle

A task is one run of north. A message you send while it runs goes into that run (`agents/inbox.py`), and north reads it before its next step. A message that arrives after north answered gets a new answer in the same task.

At most 10 runs work at once (`MAX_CONCURRENT_TASKS`), chat tasks and flow runs together. A run that waits for your card does not count. At the limit a new request is refused at once. A flow run, which has its record already, waits in the queue for room.

### 6.5 Task state, recovery and cleanup

| Store | Holds |
|---|---|
| `runs.db` | One row for each run, a chat task or a flow run: its request, status, position, heartbeat, whether it acted, and how it ended |
| `tasks/tasks.db` | `agent_runs`, `agent_run_events` and `skill_usage`: each run, its checkpoint, its events and the skills it used |
| `tasks/<task id>/` | The task's working files |
| `notes/<task id>/` | Notes and plans to keep; never deleted by cleanup |

**One way to run work.** `Orchestrator._process` is the lifecycle of every run. A kind of run supplies only its work: a chat request is one free agent step, and a flow run is its ordered steps (`FlowRunner._steps`, started through `Orchestrator.run_work`). The work says how it stopped, and the lifecycle does the rest.

| Concern | The one rule |
|---|---|
| Record | `runs.db` has the run's row before any work starts, and keeps it when the run ends. |
| Status | One set of values (`ledger.TaskStatus`), read from the ledger rows by one function (`status_of`). |
| Missing model, network or credit | The run waits in the one queue and goes on where it stopped. It never fails for it. |
| Pause, resume, cancel | The same three calls for every run. A card never times out. |
| Retry | At most 3 attempts in total. Never after the run began to change something, and never for a missing resource. |
| No progress | The one watchdog stops a run whose heartbeat has not moved for 24 hours. |
| Restart | See below. |
| The run ended | One place closes what its tools opened, releases its cards, writes the total cost and the ending row, sends the ending stream event, and starts learning. |

Two things differ by kind. A chat task that cannot go on by itself ends failed, and you send it again. A flow run keeps its place, pauses and asks you (Resume or Discard). And north's own scheduled upkeep is quiet: it leaves no task rows unless it stops.

The goal check, the result audit and the answer to a late message belong to the chat request. Step order, inputs, the skill contract, step checks, the judge and the notice for a scheduled result belong to the flow. A flow run that is a step of another task (a test run an agent starts) only keeps its own record, because its task's lifecycle covers it. A coding run is a child run of its task (Section 6.5 table, `agent_runs`), not a run of its own kind.

**Restart.** The conversation is saved after every step. A pause or a restart therefore continues the run where it stopped. At startup, `reconcile.py` applies one rule to every run that was in flight. A paused run and a queued run are left as they are. A run that had not begun to change anything runs again where it stopped, by itself. A run that already changed something does not, unless `NORTH_RESUME_SIDE_EFFECTING_TASKS` is on. Nor does a run that is older than 24 hours or was resumed 3 times. Such a chat task fails; such a flow run pauses at its step and asks you.

A resumed flow step continues from its agent's checkpoint when that agent run can continue. When it cannot, the stopped step runs again and is told so.

The `nightly-cleanup` flow (03:00) removes what is older than 365 days: runs, events, detailed ledger rows and task files (`NORTH_TASK_CLEANUP_COMPLETED_DAYS`, `NORTH_TASK_CLEANUP_FAILED_DAYS`, `NORTH_HANDOFF_RETENTION_DAYS`; 0 keeps task files for good). Empty task folders go at once, and the folder of a running task is never touched. Each task's final answer and its ending stay in the ledger for good.

### 6.6 Failure Handling

`classify_error()` in `failure_handler.py` gives each failure a stable tag, written to the ledger's `error_type`: `model_unavailable`, `bad_request`, `rate_limit`, `context_overflow`, `timeout`, `network`, `parse_error`, `config_error` or `logic_error`. The tag is a label. What happens next is decided by these rules:

| What failed | What north does |
|---|---|
| A model or the network is missing (`inference.exceptions.missing_resource`) | The run waits in the queue and continues where it stopped when the model is back. It does not fail. |
| `config_error`, `bad_request` | Fails at once: a retry would get the same error. |
| Anything else | Tries again, at most 3 attempts in total, after 2 and then 4 seconds. Never after the run began to change something. |

These rules hold for a flow step as for a chat task. When they end in a failure, a chat task fails and a flow run pauses at that step.

A failed model inside a run is handled lower down: the router moves to the next model (Section 8.5).

**The answer is checked too.** `result_audit.py` compares what an answer claims with the tools that succeeded. North gets one chance to do the work or drop the claim, and what stays unproven is marked.

### 6.7 Orchestrator REST API

The Orchestrator exposes a local REST API, on `localhost:8000` unless started on another port; the server records where it listens in `<NORTH_HOME>/run/server.json` (0600), which is how the CLI finds it. The CLI, the TUI and the dashboard are clients of it.

All endpoints require the shared secret header `X-North-Secret: {secret}` (see Section 9.1), or a dashboard session. Before sending the secret, the CLI asks the server to prove it holds it (`GET /health/proof?nonce=`, answered with an HMAC of the nonce), so nothing else listening on the port receives it. A dashboard session is issued only to a browser signed in here: once, by the one-time link `north web` asks for with the secret (`POST /web/api/pair`), then by the key that sign-in leaves in the browser's cookies. Being on the same machine is not enough.

```
POST   /orchestrator/task                     submit a prompt
GET    /orchestrator/tasks                    the active tasks
GET    /orchestrator/task/{id}                a task's status and output
DELETE /orchestrator/task/{id}                cancel a task
POST   /orchestrator/task/{id}/pause          pause it; /resume continues it
POST   /orchestrator/steer                    send a message to a running task
POST   /orchestrator/cancel/{id}              stop a task or a job; /cancel-all stops everything
GET    /orchestrator/tasks/{id}/runs          the task's agent runs
GET    /orchestrator/runs/{id}/events         one run's events
GET    /orchestrator/stream/{task_id}         live events of one task (SSE); /stream has all of them

POST   /orchestrator/approval/respond         answer a card
POST   /orchestrator/approval/overrule        change a decision north made for you

GET    /orchestrator/ledger                   entries, with filters; /ledger/search is full-text search
GET    /orchestrator/metrics                  task counts, success rates, costs and times
GET    /orchestrator/inference/costs          cost summary; also /models and /catalog
GET    /orchestrator/tools/confidence         tool confidence scores

GET/PUT/DELETE /orchestrator/context/{doc}    a context document
POST   /orchestrator/context/add              give north text, a file or a URL

GET/POST /orchestrator/cron                   schedules; PATCH and DELETE /cron/{name}
GET/POST /orchestrator/jobs                   the job queue; DELETE /jobs/{id}
GET/POST /orchestrator/settings               user settings
POST   /orchestrator/transcribe               audio to text
POST   /orchestrator/webhooks/{source}        run a task for an outside service (Section 11.5)
POST   /orchestrator/coding/gate, /coding/ask used by coding agents; they check the run's own token
GET    /health                                state of the server and its background loops
```

The dashboard's own routes are under `/web/api` (`web/README.md`). FastAPI lists every route at `http://127.0.0.1:8000/docs`.

---

## 7. Agent Layer

### 7.1 One agent

North does everything: chat, research, writing, smart home, and code, which it hands to the installed Claude Code or Codex (`coding_agents/README.md`). A specialism (news briefing, job applications, smart home control) is a skill on north, never an agent of its own: an agent that is only a prompt is a skill. There is no delegation between agents and no planner.

```
agents/north/
  agent.py              <- NorthAgent, a thin AgenticLLMAgent subclass
  config.yaml           <- agent: north, and the tag of the skills it is offered
  prompts/system.md     <- north's system prompt
```

Skills and flows saved before north was the one agent name `agent: general` in their execution contract. North reads none of it, and keeps it as written: an active flow's fingerprint includes it, and changing it would send the flow back to be tested.

### 7.2 Global Tool Catalog

`ToolRegistry` (`tools/registry.py`) walks every tool package directory and registers each
`Tool` subclass it finds. Directory names organize implementations; they do not create
allowlists. Every registered tool is available to north.

At task start, north searches the tool-description embedding index using its task, role,
selected skills, and current plan. The top relevant tools are injected as function schemas.
Exact names in the task or selected skills and essential loop controls are force-included.
If the index is unavailable, north exposes the full catalog rather than
silently losing capabilities.

The built-in `find_tools` control searches the same global catalog and adds matches to the
next step, so north can recover when its first set missed a capability.
Tools created or discovered at runtime join the catalog immediately. Confidence is a
hint about reliability and never hides a tool.

### 7.3 Confidence Scoring

Every tool has a confidence score from 0.0 to 1.0. Scores are updated after every tool use via an **exponential moving average (EMA)** with a base smoothing factor α = 0.10 (it scales up on consecutive failures, see below):

```python
outcome = 1.0 if was_helpful else 0.0
new_confidence = clamp(0.10 * outcome + 0.90 * current_confidence, 0.0, 1.0)
```

The EMA means recent behavior dominates: a tool that failed early but now succeeds reliably recovers its score in ~10 successful uses.  The old fixed-delta approach (`+0.05 / -0.03`) took ~27 successful uses to recover from a low score - far too slow for the system to adapt.  Default prior for unseen tool pairs: 0.50.  Reliable filesystem/shell tools are seeded at 0.80 on startup via `seed_defaults()`.

**Persistence:** confidence scores are stored in `~/.north/tools.db`.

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

On startup, all confidence scores are loaded from `tools.db` into memory. Every tool use updates the in-memory score and writes the update to `tools.db` in a single atomic transaction (`BEGIN IMMEDIATE`) so two concurrent updates for the same (agent, tool) cannot clobber each other. Every confidence update is also logged to the Ledger with `source: system`.

### 7.4 The ReAct Loop

North runs a ReAct loop on the provider's function calling API: the model gets typed tool definitions and returns structured calls. There is no JSON to parse out of text.

```
messages = [system_prompt, user_message_with_task_and_context]
tools    = [typed function defs from tool.schema() for each tool]
           + [request_approval, ask_user, request_secret, find_tools]

loop (at most 120 steps, NORTH_AGENT_MAX_ITERATIONS):
  read new messages from you
  compact older tool results when the context is 75% full
  response = complete_with_tools(messages, tools, token_callback)

  if response.type == "message":
    stream tokens to SSE; return final answer      # done

  if response.type == "tool_calls":
    run read-only calls in parallel; run mutating calls one at a time
      under a per-workspace lock
    record confidence via ConfidenceTracker
    emit tool_called + tool_result SSE events
    append assistant tool-call turn + tool results to messages
    save a checkpoint
    continue
```

**When it stops without an answer.** At 120 steps the run gets one more model call that may only write: it says what is finished and what is left, and the run ends as blocked (`agents/step_limit.py`). The same call that gives the same result gets a note at 3 times and ends the run at 6 (`agents/repeated_calls.py`).

**Token streaming (Section 8.7):** when the model produces a text response (the final answer), individual tokens are forwarded to the caller via an async `token_callback`.  `AgenticLLMAgent` passes a callback that emits `token` SSE events, so every open interface shows the answer as it is written.

**Tool schemas:** every `Tool` subclass declares a `parameters_schema` class variable (JSON Schema object).  The base class `schema()` method wraps it in the OpenAI function definition format.  Tools without an explicit schema use `{type: object, additionalProperties: true}` as a safe default.

**`request_approval` tool:** a built-in loop tool, for one thing that takes several calls (fill a form and submit it).  The agent names each call exactly as it will make it; `ToolRegistry.ask_ahead` prepares each as `Tool.execute` would and `Approvals.decide_ahead` decides them together, on one card when the mode asks, so those exact calls then run once each without another card.  A single call needs no `request_approval`: the tool asks.  With `wait: false` it instead leaves finished work for the user and carries on.  One card per requirement (CODING_STYLE §7.3).

### 7.5 The If-Unsure-Ask Rule

1. Check memory first. The answer is probably already there.
2. Make a reasonable choice, go on, and say so in the answer.
3. If the choice matters and there is no clear answer: stop and ask, with the `ask_user` tool.

`ask_user` shows a question card and waits for your answer, for as long as it takes. In autonomous mode the memory decider answers when it can (Section 9.4). Your answer goes back to north as the tool result, and to the ledger as `clarification`, so memory can learn from it.

### 7.6 Browser, artifacts and MCP servers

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

---

## 8. Inference Router

The Inference Router selects the appropriate LLM for every inference call in the system. Fully dynamic: no hardcoded model names in application code, no static config file for model assignments, and no quality table maintained by hand. Which model serves a call is decided from **downloaded model data** - measured coding and agentic scores, declared capabilities, published context windows and prices - ranked per part of the task.

### 8.1 Providers

Inference is served by a `ModelDispatcher` that fans out across multiple providers. A shared provider registry owns setup metadata, authentication type, construction, and fallback order. API-key providers and rotating OAuth providers share the same credential contract, while wire transports remain provider-specific. Any one configured provider is enough to start North.

| Provider | Authentication | Notes |
|---|---|---|
| OpenRouter | `NORTH_OPENROUTER_API_KEY` | The broadest model catalogue; transcription. |
| Groq | `NORTH_GROQ_API_KEY` | Fast completions with a free tier; transcription. |
| Gemini | `NORTH_GEMINI_API_KEY` | Completions with a free tier; embeddings. |
| Anthropic | `NORTH_ANTHROPIC_API_KEY` | Claude models, through the official SDK. |
| Mistral | `NORTH_MISTRAL_API_KEY` | Completions. |
| OpenCode Zen | `NORTH_OPENCODE_ZEN_API_KEY` | Free and paid completion models. |
| Local models | `NORTH_LOCAL_MODELS_URL` | A model server on this computer: `llama-server`, Ollama or LM Studio. |
| Local embeddings | none | Always present. Serves the EMBEDDING capability on-device (BAAI/bge-small-en-v1.5, the model's own ONNX export driven by onnxruntime in `inference/providers/onnx_encoder.py` - no torch, no network). No chat models, so completion routing is unaffected. |
| OpenAI Codex | Browser OAuth | Experimental Responses transport; North retains its own tool loop and locally records response/item/request IDs, event types, and rate-limit metadata per agent run. |

All providers share the same `Provider` protocol (`inference/provider.py`) and are registered into a single `ModelDispatcher` at startup via `inference/factory.py:build_router()`. OAuth tokens are owned by North, atomically persisted with private permissions, and refreshed per request through the shared credential interface.

### 8.2 Model Routing

Selection is driven by fetched facts, not by model names. One router, the chain (`inference/routing/router.py`), picks every model. Each pick is written to `models.db`, and `north routing` shows why each part ran on its model.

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

**Parts (`inference/routing/parts.py`).** Every LLM call already carries a `component` label; it is now the routing key. For example, `approval_decider` is ranked on measured intelligence, and `north:compact`, which runs *inside* north's own loop, on cheapest. So north gets the best model for the work while its own summaries cost little. Profiles are data, overridable per install under a `routing` key in `settings.json`. Requirements the profile does not state are derived from the request: a call carrying tools needs tool support, a 47k-token prompt needs a 47k window, `json_mode` needs structured output.

**Chains (`inference/routing/chain.py`).** A chain is *every* qualifying model for a part, ordered best first, with the free tier as its tail rather than a separate fallback list. One ranking axis per part; cost is a filter (`max_price`) and the tie-break, never blended into the score. Ordering is deterministic, so per-task stickiness is redundant. Models with no measured score are ranked by a price-percentile prior derived from the catalog's own score distribution, capped at the measured median so a guess can never lead a chain.

Chains are rebuilt only when the catalog is, so the hot path never touches SQLite; a call only *narrows* its part's cached chain (~0.2 ms). Context and payload limits are kept distinct - compaction fixes one and is useless against the other - so only a genuine context overflow raises `ContextTooLargeError`. An endpoint whose provider is not currently configured is skipped with a reason rather than failing its model.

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

A request says what it is through its `component` label (`north`, `approval_decider`, `critic`, ...), and the router picks the model from that part's profile (`inference/routing/parts.py`) plus what the request itself needs (tools, JSON, context size). There is no per-call priority, and an agent names no models.

### 8.5 Automatic Fallback Chain

Every `complete()` and `complete_with_tools()` call walks its part's ordered chain until one model succeeds. These exceptions move it to the next one:

- `ModelRateLimitedError` - raised on HTTP 429. Cools the `(model_id, provider)` pair for the wait the provider named, and advances to the next candidate.
- `ProviderUnavailableError` - raised on HTTP 502, 503, 504 and a failed connection. Counts one vote toward the provider's breaker, cools the model that saw it, and advances to the provider's next endpoint.
- `PaymentRequiredError` - raised on HTTP 402. Applies a 24-hour cooldown and advances.
- `InferenceError` - raised on HTTP 400 (unsupported parameters, bad model ID), 500 and other provider errors. Cools the model and advances to the next candidate.

A failure that names no wait cools its model for 0.5 s, then twice as long for each failure in a row, up to 60 s. An answer from the model starts the doubling again (`inference/cooldowns.py`).

When every candidate failed or is cooling down, the router waits for the soonest cooldown and walks the chain again. It does this while the waits fit in 40 s, and at most 8 walks for one call. So a chain of one model tries again after 0.5, 1, 2, 4, 8 and 16 s, as the Anthropic SDK does (issue #82, item 5). Only then is `AllModelsRateLimitedError` raised, with the soonest wait, which the agent loop can wait out. A failure that needs an action, such as billing or a rejected key, names no wait, so it is not waited for.

Every inference call is logged to the Ledger with `source: inference_router`:

```
source:     inference_router
component:  north
model_used: anthropic/claude-sonnet
tokens_in:  1240
tokens_out: 380
cost_usd:   0.0024
task_id:    abc123
```

`CostTracker` (an `InferenceRouter` decorator) intercepts every `complete()` and `complete_with_tools()` call and accumulates `cost_usd` keyed by `task_id`.  The Orchestrator emits the total in the `task_completed` event.

Cost summary available via the CLI:
```bash
north inference costs --period week
north inference models           # the models north can reach, by capability
north routing --task <id>        # why each part of a task ran on its model
```

### 8.6 JSON Mode

Callers that expect a structured JSON response (the goal check, the approval decider, the extraction pipeline) pass `json_mode=True` in their `CompletionRequest`.  The router forwards this as `response_format: {type: json_object}`.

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

`InferenceRouter.transcribe()` sends audio to a connected provider with a transcription model, such as OpenRouter or Groq. It has the same fallback as completions. With no such provider, voice input does not work.

### 8.9 Embeddings

Embeddings back tool selection, the code index and memory recall - all of it high volume, latency sensitive, and about the user's own data. Of the remote providers north talks to, **only Gemini sells embeddings**: OpenRouter's catalog has none, Groq has none, and Codex refuses outright. One empty key therefore used to disable every semantic index at once; north kept working but fell back to keyword overlap and to injecting all tools into every prompt.

They are now served on-device by default (`inference/providers/local_embeddings.py`, driving `inference/providers/onnx_encoder.py`). An earlier version of this provider used a *static* embedding model - inference as numpy over a lookup table, so it matched only literal word overlap and could not see that "when do I graduate" is answered by a fact about May 2027. Measured on 220 real facts, it put the right fact in the injected set 82% of the time and ranked the fact answering "what is my name" 94th. It was replaced by `BAAI/bge-small-en-v1.5` (384-dim, CLS pooling), driven from the model's own ONNX export directly via `onnxruntime` + `tokenizers` in ~40 lines - not `fastembed` (pulls in `loguru`, banned by CODING_STYLE §22) or `sentence-transformers` (~2 GB via `torch`). It reaches 93% on the same measurement and ranks the name fact 1st. The weights are fetched once on first use and cached on disk; if that fails the provider reports no models and north degrades exactly as before. Remote embedding providers remain as a fallback.

**One embedding space per store** (`utils/vector_space.py`). Similarity is only meaningful between vectors from the same model - compare across two and cosine similarity returns a confident, meaningless number. No store recorded which model produced a row, so a change of embedding provider would have silently poisoned every search. Each store is now stamped with its model and clears itself when that changes; every vector north keeps is derived data (tool descriptions, code chunks, document chunks are all still on disk), so a space change discards a cache rather than losing anything. An unstamped store is adopted rather than wiped, so upgrading does not force a full re-index. Because of this invariant, embedding selection is deliberately *not* subject to the usual tie-break: `ModelDispatcher._prefer_local` puts the local model first every time, since alternating between two embedding models would empty and rebuild every index in turn.

---

## 9. Approval Layer

The Approval Layer is the primary interface between north and the user for consequential outputs. You meet it as cards: in the dashboard and the terminal.

**One entry point.** Every tool call that changes something reaches this layer through `Tool.execute()` → `Approvals.decide()` (`approval/approvals.py`): the tool describes the call, `ApprovalPolicy` rules on it, and only an ASK becomes a card. No tool gates itself, so none can forget to; an architecture test enforces it (CODING_STYLE §7.3).

### 9.1 Notifications and Security

A card is shown in every open interface, and `TerminalNotifier` prints it. `BatchingNotifier` wraps the notifier and joins finished work into one alert (Section 9.8).

**Security:** every API call needs the shared secret in `X-North-Secret`, or a signed-in dashboard session (Section 6.7). The secret is generated at first start and stored in `~/.north/secret.key`, readable only by you. A small callback server on `127.0.0.1:8001` (`NORTH_CALLBACK_PORT`) also takes a button's decision with the same secret, and forwards it to `POST /orchestrator/approval/respond`.

```
A tool describes the call -> ApprovalPolicy rules on it
  allowed  -> it runs, and a decided card says who allowed it and why
  refused  -> north is told why, and a decided card is kept
  ask      -> a card waits for you
                -> you answer in any interface
                -> POST /orchestrator/approval/respond
                -> the ledger and the approval memory keep your answer
                -> the action runs, or north is told you said no
```

### 9.2 Three Card Types

**Information cards:** completed autonomous work requiring no action.
```
"Your weekly meal plan is ready."
"Portfolio summary: up 2.3% this week."
```

**Approval cards:** consequential actions requiring explicit sign-off before execution.
```
"Book flight SFO to NRT for 32,000. June 12 to 19."
  [Approve]  [Reject]
```

**Question cards:** genuine ambiguities the agent could not resolve from context.
```
"Do you prefer to stay in Shinjuku or Shibuya for the Japan trip?"
  [Shinjuku]  [Shibuya]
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

### 9.3 Where Cards Live

The dashboard's **Inbox** has every card: what waits for you, what only informs you, and what was decided. The same cards appear in the session that raised them and in the TUI. A field that can be edited is edited in the dashboard.

### 9.4 The Decision: `ApprovalPolicy`

Whether north acts without asking is decided in exactly one place -
`ApprovalPolicy.rule()` in `approval/policy.py`. A tool describes what it is
about to do as an `Action`; the policy rules on it. Tools do not read the
approval mode.

Precedence, hardest evidence first. The first tier that matches wins, so a
later, softer tier can never overturn an earlier, harder one:

| # | Tier | ask | safe | autonomous | yolo |
|---|---|---|---|---|---|
| 1 | Read-only | allow | allow | allow | allow |
| 2 | North's own notes, a command that wrote only to its task's folders with no network, or an edit in a coding run's isolated copy | allow | allow | allow | allow |
| 3 | An edit by north's own tools inside a git repository (that is `coding_agent`'s work) | refuse | refuse | refuse | refuse |
| 4 | Yes to everything | - | - | - | **allow** |
| 5 | A change to north's own settings | ask | ask | ask | (allowed by 4) |
| 6 | Recognised as catastrophic (`rm -rf /`, a fork bomb) | refuse | refuse | (tier 11 decides) | - |
| 7 | **The card carries work for review** | **ask** | **ask** | (tier 11 decides) | - |
| 8 | A rule you made from an answer (`approval/coverage.py`) | - | **refuse**, for "never" only | **allow / refuse** | - |
| 9 | The safe list: a listed command, an edit in the workspace | - | **allow** | **allow** | - |
| 10 | Your own answer to this exact action, replayed | - | **allow / refuse** | **allow / refuse** | - |
| 11 | The memory decider (a model given your memory) | - | - | **allow / refuse** | - |
| 12 | Anything else | ask | ask | ask, when tier 11 could not decide | - |

A yes is never replayed for a send, a payment or a change to north (tier 10). The safe list never holds a send or a payment (tier 9). Two checks come before the table, in `approvals.py`: a send or payment this task or flow already made is not made twice, and a path you said no to stays closed for the task.

**What your answer covers (tier 8).** An answer covers the one action you gave it to. After you answer a card that sends, spends or leaves the sandbox, north asks once for each kind of action what the answer covers: only that one, more like it up to a number each day, or never. The reply is a rule that code checks before any model. It holds in the flow you gave it in, and a payment's rule stops at its amount. "Never" holds everywhere.

**How well north knows you.** In ask and safe, `approval/readiness.py` has north guess your answer to each card and compares the two. A page opened from Settings shows the result for each area of work. It only informs you: no code reads it to allow anything.

Tier 11 is `approval/decider.py`. In autonomous it reads the facts about you that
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
you. Prepared work (tier 7) skips tiers 8 to 10 and goes straight to it,
because none of them reads the fields. An action that sends, spends, destroys or
leaves the sandbox is approved only when something you stated covers it; an old yes
to a similar payment or to an action of the same kind does not.

Questions follow the same modes through `ApprovalPolicy.answer()`: yolo gives
the yes answer, autonomous asks the memory decider, ask and safe always ask you.

Tier 7 is why a card carrying prepared work is never auto-decided in ask or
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
(tier 9) is measured against `granted_workspace` - the task's folder as the
server granted it, carried on `AgentPayload` and `ToolInput` beside `params`,
never inside them. A run can only narrow it (`utils.edit_scope.narrow_workspace`),
and a coding run is granted its copy. The model's `workspace` argument
still sets where a tool runs; it no longer decides whether an edit is asked about.

**A replayed decision (tier 10) is keyed by the action, not the card's text.** A
card carries `action_key` (`Action.describe()`), and the answer is recorded
under it - the same key the policy recalls by.

### 9.5 No Floor in Autonomous and Yolo

In ask and safe, work that north prepared always comes to you, and the few catastrophic shapes are refused. In autonomous the memory decider judges both, and in yolo everything is yes, also what you said never to do. Choosing one of those modes is choosing to make it the only authority. Two limits stay in autonomous: a change to north's settings asks you, and a send or payment needs something you stated.

### 9.6 Learning From Your Answers

Each approval, rejection and answer is kept in `approval_memory.db`, with your reason and what you edited. It is used in three ways: an exact repeat is replayed (tier 10), a rule you make is enforced (tier 8), and the memory decider reads the answers that match. Your answers to questions also go to the ledger, where memory can learn a judgement rule from them. You can withdraw an answer or a rule on the Memory page.

### 9.7 Event-Based Approval Waiting

When a coroutine needs to wait for a user decision (north star conflict approval, mid-task `request_approval` tool call), it calls `approval_store.wait_for_decision(card_id)` rather than polling in a loop.

```python
card = await approval_store.wait_for_decision(card_id)   # wakes when you answer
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

Every interface is a client of the same local API, and shows the same tasks, cards, memory and settings.

| Interface | Start it with | For |
|---|---|---|
| **Dashboard** | `north web` | Everything: sessions, the Inbox, tasks, flows, files, memory, skills, tools, views, system state and settings |
| **Terminal (TUI)** | `north` | Chat with streamed answers, cards, and slash commands (`/help`) |
| **Commands (CLI)** | `north <command>` | Scripts and quick checks |

### 10.1 Dashboard

A React app in `web/src`, built into `web/dist` and served by north at `/app`. `north web` opens it with a one-time link that signs the browser in. Its pages and rules are in `web/README.md`, and every page is drawn from one UI kit (CODING_STYLE §5.1).

### 10.2 Live events

`GET /orchestrator/stream/{task_id}` sends a task's events as they happen, and `GET /orchestrator/stream` sends all of them. A client that connects late first gets the recent ones again. The main events:

```
north_star_checking / _aligned / _conflict   the goal check
executing                                    north started
agent_started, agent_completed, agent_failed a run of north
agent_cooldown                               waiting before another attempt
model, model_response, inference_call        the model in use, what it decided, what it cost
reasoning, token                             text as it is written
stream_reset                                 the text so far is being replaced
tool_called, tool_result, tool_timing        a tool call
plan_updated                                 north's checklist
memory_recalled, memory_used                 what memory the run got and used
compaction                                   the history was shortened
approval_required, approval_responded        a card
task_completed, task_failed, task_cancelled, task_rejected, task_needs_attention   how it ended
```

### 10.3 Commands

Every command, with its options, is on the [landing page](https://kushagrabainsla.github.io/north/#commands), and a test keeps that list equal to the code. `north --help` shows the same. The groups are in `cli/README.md`.

---

## 11. Cron and Async Jobs

North runs work on a schedule and for events. Every job goes through one SQLite queue. The details are in `jobs/README.md`.

### 11.1 Job Queue

`~/.north/jobs.db`, table `job_queue`. Times are Unix epochs.

```sql
CREATE TABLE job_queue (
  job_id          TEXT PRIMARY KEY,
  type            TEXT NOT NULL,    -- cron | event | async | retry
  agent           TEXT NOT NULL,
  task            TEXT NOT NULL,
  payload         JSON,
  status          TEXT NOT NULL,    -- pending | running | completed | failed | cancelled | needs_attention
  priority        INTEGER NOT NULL, -- 1 (high) | 2 (medium) | 3 (low)
  scheduled_epoch REAL NOT NULL,
  started_epoch   REAL,
  completed_epoch REAL,
  retry_count     INTEGER DEFAULT 0,
  max_retries     INTEGER DEFAULT 3,
  retry_epoch     REAL,
  created_epoch   REAL NOT NULL
)
```

`needs_attention` means that only a person can decide what comes next, so the job is never run again by itself.

### 11.2 Job Processor

It checks for due jobs every 5 seconds (`NORTH_JOB_POLL_INTERVAL_SECONDS`) and runs a job's flow, or starts its task. A failed job is tried again after 30 seconds, doubled each time, at most an hour. A job that a stopped north left running goes back in the queue. After a start, a schedule missed in the last 24 hours runs once, and says how late it is.

A job's flow run is a run like any other: the job id is its task id, and the orchestrator's lifecycle runs it (Section 6.5). The job only starts it. Up to 8 jobs are dispatched at once, and the limit of 10 working runs counts them with the chat tasks. A job that comes back after a restart does not run its flow again by itself: the restart rule has already decided what its run does. A firing replaces an earlier run of the same flow that still waits for a model or for your answer, as before.

### 11.3 Cron Jobs: System Built-in + Provisioned + User-Defined

The `CronScheduler` runs as a single asyncio background task. It sleeps until the
next schedule is due, at most 60 seconds, so a new schedule takes effect within a minute.

**System built-ins** (`jobs/scheduler.py` - `SYSTEM_CRON_ENTRIES`, exposed as
`V1_CRON_ENTRIES`):

| Schedule | Runs | When |
|---|---|---|
| `task_context_cleanup` | `nightly-cleanup` | 03:00 |
| `nightly_check` | `nightly-check`: asks each provider and connection if it still works | 03:30 |
| `fact_upkeep` | `fact-upkeep`: retires facts whose last day has passed | 00:05 |
| `rules_to_confirm` | `rules-to-confirm`: offers rules for what autonomous mode decided | 08:00 |
| `waiting_cards_reminder` | `waiting-cards-reminder` | 09:00 |
| `episode_memory` | `episode-memory`: writes a note about each finished task | each hour |
| `skill_learning` | `skill-learning`: makes skills from tasks that worked | each hour |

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
You can manage them in the conversation, in the terminal, on the Flows page or through the API:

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
   → north calls `create_flow` action `schedule` with `message` and `run_at` (local time)
2. API: `POST /orchestrator/jobs` with `scheduled_at` field

### 11.5 Event-Driven Jobs

**Webhook ingestion** - external services send `POST /orchestrator/webhooks/{source}` with an `X-Webhook-Secret` header and a JSON body containing a `prompt` and optional `context` field.  The Orchestrator submits this as a task with `source: webhook` and the prompt prefixed with `[webhook:{source}]` so north knows where it came from.

```bash
curl -X POST http://localhost:8000/orchestrator/webhooks/gmail \
  -H "X-Webhook-Secret: $NORTH_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Recruiter from Stripe replied to your application", "context": "sender: recruiter@stripe.com"}'
```

A webhook sent twice within 60 seconds becomes one task (`NORTH_IDEMPOTENCY_WINDOW_SECONDS`).

---

## 12. Storage Model

Everything is in north's home: `~/.north`, or the folder in `NORTH_HOME`. It is SQLite in WAL mode, JSON and plain files.

### 12.1 File Layout

```
~/.north/
  ledger.db              <- everything that happened (append-only)
  memory.db              <- the context documents: user, judgement rules, north stars, soul
  facts.db               <- facts about you, with embeddings
  episodic.db            <- a note about each finished task, with embeddings
  memory_use.db          <- how often each memory item was given to a task and used
  approvals.db           <- cards
  approval_memory.db     <- your decisions and rules, the safe list, north's guesses
  notices.db             <- what north told you
  jobs.db                <- the job queue and schedules
  runs.db                <- every run: chat tasks and flow runs, in flight or ended
  tasks/tasks.db         <- agent runs, their events and checkpoints, skill usage
  tasks/{task_id}/       <- a task's working files
  notes/{task_id}/       <- notes and plans to keep, never deleted by cleanup
  models.db              <- model facts, endpoints and routing decisions
  tools.db               <- tool and model confidence, readings of MCP tools
  tool_index.db          <- tool descriptions with embeddings
  web.db, web_access.db  <- dashboard sessions, and the browsers signed in
  browser/               <- browser profiles, accounts and the extension
  skills/  flows/  views/  learned/tools/   <- what you and north made
  mutations/             <- earlier versions of files north changed
  backups/               <- the last 7 daily copies of the memory, ledger and session databases
  settings.json          <- your settings
  .env                   <- provider keys and system settings
  secrets.json           <- keys and passwords for tools
  mcp.json               <- MCP servers you added
  secret.key             <- the shared secret
  run/server.json        <- where the running server listens
  north.log
```

### 12.2 Data Locality

north stores everything locally under `~/.north/`: context documents, ledger, jobs, and embeddings. Nothing is synced or sent off the machine except model calls to the providers you connected, voice audio to be transcribed, and what a tool sends when you allow it. There is no separate "private" tier - north is a single trusted assistant, so everything it knows is usable in any task.

### 12.3 Embedding Storage

`facts.db` and `episodic.db` are SQLite databases using WAL mode, with one embedding per row. Episodic rows are pruned on write by age only: rows older than 365 days are deleted; the row count is uncapped for now.

Similarity runs in SQLite with `sqlite-vec`. The stores sit behind `MemoryGateway`, so one can change with no change to callers.

---

## 13. End-to-End Data Flow

You write in the dashboard: "Email Priya the notes from today and book a follow-up for Friday."

```
1. The dashboard posts the message. It becomes a task.
   Ledger: source=prompt, status=pending

2. The ask sends something, so it is checked against your goals (north_stars.md).
   It fits. Ledger: north_star_check_aligned

3. North starts. It gets the core card of your profile, the facts and task notes that
   match, the list of skills, and a first set of tools.

4. The model calls read-only tools to find the notes. They run at once, with no card.

5. The model calls the mail tool. The tool states that this sends something to a person.
   In ask and safe, a card shows the exact message. It waits as long as you need.
   In autonomous, a rule of yours or something you stated must cover it; if not, a card waits.

6. You change a line and approve. The mail is sent with your change.
   Approval memory keeps your answer. North asks once what it covers.

7. The same happens for the calendar event. A "no" with a reason goes back to north,
   which can try another way.

8. North answers. The answer is compared with what the tools did.
   Ledger: agent_completed, then task_completed, with the cost.

9. In the background, memory learns from your message and writes a note about the task.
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
  agents/                 <- the agent loop and north, the one agent
  approval/               <- cards, the one place that decides, rules and the safe list
  bootstrap/              <- reads your files once, during setup
  cli/                    <- Typer commands and Textual TUI
  coding_agents/          <- hands code to Claude Code and Codex
  config/                 <- settings, secrets and dependency wiring
  context/                <- repository instructions and the repository map
  evals/                  <- the coding scoreboard
  experiments/            <- measurements behind decisions, with their results
  flows/                  <- flow definitions, runs and validation
  guides/                 <- the user guides (Astro)
  inference/              <- providers, routing, facts, rate limits, auth
  jobs/                   <- queue, scheduling, cron persistence
  ledger/                 <- audit models and SQLite writer
  mcp_client/             <- MCP servers north starts or reaches (over the official SDK)
  memory/                 <- documents, facts, episodes, embeddings
  orchestrator/           <- task lifecycle, API routes, execution pipeline
  policies/               <- the self-edit rule for learned files
  resources/              <- prompts, built-in skills and flows, the safety policy, the browser extension
  site/                   <- the landing page
  skills/                 <- skill discovery, checks and learned skills
  tools/                  <- tool contracts, discovery, and the global tool catalog
  utils/                  <- shared helpers
  views/                  <- panels north makes
  web/                    <- dashboard routes (*.py), its source (src/) and its build (dist/)
  docs/
    adr/                  <- durable architecture decision records
    refactor/             <- long-running refactor plan and status ledger
    MODULES.md            <- developer-readable module catalog
  tests/
    unit/
    integration/
    live/                 <- tests with the installed coding agents
  .github/workflows/      <- CI, the Docker image and the site
  pyproject.toml          <- Python distribution and tool configuration
  MANIFEST.in             <- source-distribution exclusions
```

Packages stay at the repository root by decision ([ADR 0004](adr/0004-keep-top-level-packages.md)).

---

## 15. Open Questions

The following are deliberately deferred. No coding agent should make decisions on these without explicit spec updates.

**Mobile app**
Nothing reaches a phone today. A mobile app would be one more client of the API.

**Multi-device Context Sync**
How `judgement_rules.md`, `north_stars.md`, and `episodic.db` stay consistent across multiple machines. Deferred until the system is stable on a single machine.

**Episodic Store Pruning**
`episodic.db` is pruned on write today by age only: episodes older than 365 days are deleted, with no row cap.  A more principled strategy (deduplicate similar summaries, age out low-relevance episodes, and re-introduce a cap as the store grows) is not yet designed.

**Embedding Model Upgrade Path**
Embeddings moved on-device (`BAAI/bge-small-en-v1.5`, 384-dim, see Section 5.7) so there is no external model catalog to track. If a better on-device model appears, the store needs the same `ensure_vector_space_reembed` migration path used for the model2vec swap: clear the embedding column, not the rows, and re-embed as a background task. Not yet needed, but the path exists and is exercised.

**Task-Level Fact Recall Gating**
Fact-topic gating (Section 5.8) scopes recall by the *caller's domain*. It does not decide, per task, whether personal facts are wanted at all - `general` and any other domain absent from `_FACT_TOPICS_BY_DOMAIN` recall against the raw prompt text unconditionally. The meaning floor (Section 5.7) now gives small talk ("hey", "thanks") no facts. It cannot do the whole job: measured on a real store, an unrelated task prompt ("deploy to production") and a genuine personal question score in fully overlapping ranges, so such a prompt still gets up to 10 facts. A fix needs a task-intent signal upstream of the similarity search - not yet designed.

**Persona Layer**
Loading mental models of specific thinkers as advisory lenses on Orchestrator decisions. Deliberately post v1.

**Offline Transcription Fallback**
Voice input depends on a connected provider. A local Whisper variant (`mlx-whisper`) behind the same `InferenceRouter` interface would close this gap, but the switching policy is not yet defined.

---

## 16. Tech Stack

Every technology choice here is a firm decision, not a suggestion. Coding agents must not substitute alternatives without an explicit spec update.

### 16.1 Language and Runtime

**Python 3.12+**
The entire backend is written in Python. The dashboard is TypeScript.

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
- All REST endpoints (Section 6.7) and the dashboard's routes
- SSE stream via a custom `EventStreamManager` in `orchestrator/stream.py` using FastAPI's built-in `StreamingResponse` - no external SSE library
- Request and response validation via Pydantic models
- Automatic OpenAPI docs at `localhost:8000/docs` (available in development)

Uvicorn handles:
- ASGI server
- Single process, single worker (localhost only, no load balancing needed)
- One asyncio event loop

The callback server (Section 9.1) is a second small FastAPI app on `127.0.0.1:8001`, in the same process.

### 16.3 Database

**SQLite via the standard library**
All SQLite access uses Python's built-in `sqlite3` module directly. No ORM. Raw SQL only.

WAL mode is enabled on every database at connection time:
```python
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("PRAGMA synchronous=NORMAL")
```

The databases are listed in Section 12.1. Each store creates and changes its own tables (CODING_STYLE §11.4).

### 16.4 Async

**asyncio (standard library)**
Concurrency uses Python's built-in `asyncio`. No Celery, no Redis. Blocking work, such as SQLite and files, runs in a thread with `asyncio.to_thread`. The job processor and the other loops run in the server's event loop.

### 16.5 LLM and Inference

**Direct provider APIs, over httpx**
North calls each provider's own API (Section 8.1). Only Anthropic uses its SDK, because its API is not OpenAI-compatible. There is no LLM framework (LangChain, LlamaIndex). `ModelDispatcher`, built by `inference/factory.py:build_router()`, does selection, fallback and logging. Embeddings run on this computer (Section 8.9).

### 16.6 Voice Transcription

Audio goes through the same router to a provider with a transcription model (Section 8.8). There is no extra dependency on the server; `sounddevice` and `pynput` capture the audio on macOS.

### 16.7 Context Injection: File Parsing

`pypdf` reads PDFs, `python-docx` reads Word files and `beautifulsoup4` reads web pages, for `north context add` and for tools that read documents.

### 16.8 Interfaces

- **Dashboard:** React and TypeScript, built with Vite, tested with Vitest. The build in `web/dist` is committed and shipped, so an install needs no Node.
- **Terminal:** Textual (`cli/tui.py`).

### 16.9 CLI

Typer and Rich. Commands are clients of the API over `httpx`. The CLI reads `~/.north/secret.key`, and sends it only to a server that first proved it holds the same secret (Section 6.7).

### 16.10 Notifications

**TerminalNotifier (default on all platforms)**
The default `Notifier` implementation (`approval/terminal.py`) prints approval cards to stdout/logs. It works anywhere Python runs - Linux, macOS, Docker, CI.

`BatchingNotifier` wraps it. A native macOS banner notifier was removed in 2026-11: nothing had built it since 2026-05, and its buttons answered cards outside north's approval API.

### 16.11 Environment and Configuration

System settings are environment variables, or lines in `~/.north/.env`. Each one, with its default, is in [`.env.example`](../.env.example), and `config/settings.py` is the source. Most have the prefix `NORTH_`. `NORTH_HOME`, `NORTH_SECRET` and `NORTH_ENV` are read under those names.

What you change while north runs (models, approval mode, time zone, browser profiles) is in `~/.north/settings.json`, set on the Settings page.

**`~/.north/secret.key`** is generated automatically on first `north start` if it does not exist. It is never committed to the repository. When `NORTH_SECRET` is set, the file is not consulted.

**`requirements.txt`** has the exact version of each package that north installs. The tests use the same versions. `uv pip compile` makes it from `requirements.in`, which names the packages north uses directly and has the commands.

**`pyproject.toml`** holds the version (read at runtime through `utils/version.py`), the `north` command, and the tool configuration.

### 16.12 Getting Started

To install and use north, follow the [Quickstart](https://kushagrabainsla.github.io/north/guides/quickstart/). North is built for macOS, and most of it runs on Linux.

`north start` and `north web` run the server on this computer. `north start --docker` runs it in Docker instead, for a server: it needs Docker with the Compose plugin and uses `cli/docker-compose.yml`, which publishes the port on `127.0.0.1` only and mounts one workspace folder. To build the image from the source, use `docker compose -f docker-compose.dev.yml up --build`.

To work on north itself, see [CONTRIBUTING.md](../CONTRIBUTING.md).

---

*You set the destination. north handles the navigation. You live the journey.*
