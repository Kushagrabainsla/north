# Technical Features
> A reference for the most interesting engineering decisions in north.
> For the full system spec see [ARCHITECTURE.md](ARCHITECTURE.md).
> A talk on the same ideas: [Factory's orchestrator](https://www.youtube.com/watch?v=ow1we5PzK-o)

---

## 1. ReAct Loop with Native Function Calling

**What:** `AgenticLLMAgent` runs a ReAct (Reason + Act) loop using the OpenAI-compatible tools API rather than JSON-in-text prompting.

**Why:** JSON-in-text requires the model to produce a raw JSON string matching a hand-crafted schema, then parsing it with `json.loads()`. This fails silently when models wrap output in markdown fences, produce partial JSON, or hallucinate tool names. Function calling offloads schema enforcement to the provider - the model receives typed function definitions and returns a structured `tool_calls` object.

**How:**

```
messages = [system_prompt, user_task]
tools    = [typed JSON Schema defs] + [request_approval, ask_user, request_secret, find_tools]

for _ in range(agent_max_iterations):   # NORTH_AGENT_MAX_ITERATIONS, default 120
    read new messages from the user
    compact history if approaching context window limit
    response = complete_with_tools(messages, tools, token_callback)

    if response.type == "message":
        stream tokens to SSE; return final answer          # done

    if response.type == "tool_calls":
        run read-only calls in parallel via asyncio.gather()
        run mutating calls one at a time under a workspace lock
        record confidence via ConfidenceTracker
        emit tool_called + tool_result SSE events
        append (assistant tool-call turn + tool results) to messages
        save a checkpoint, so a pause or a restart continues from here
        continue
```

Within one iteration, read-only tool calls run in parallel, while mutating calls run one at a time under a per-workspace lock so two edits to the same file cannot race. The last four tools are synthetic: they are served by the loop, not the tool registry. Three of them wait for you through the shared user-interaction mediator.

**The step limit** (`agents/step_limit.py`): a run that uses all its steps gets one more call to write what it finished and what is left. No tool runs in it, and north itself states that the run was cut off.

**Stuck detection** (`agents/repeated_calls.py`): the same call that gives the same result gets a note at 3 times, and ends the run at 6. One run had made one checkbox call about 60 times.

---

## 2. Models Chosen From Facts, Not Names

**What:** no model name is written in the code. North downloads what each model can do, what it costs and how it scores, and builds an ordered list (a chain) of models for each part of its work.

**Why:** a hard-coded name breaks when a model is renamed or retired, and price alone is a poor guide to quality.

**How:**

- **Facts** (`inference/facts/`): OpenRouter's and LiteLLM's catalogs, each provider's own list, and what north itself observed, merged into `~/.north/models.db` with the source of each field.
- **Parts** (`inference/routing/parts.py`): each call names its part, such as `north` or `approval_decider`. The part's profile says what to rank on (coding, agentic work, intelligence or price) and what the model must support.
- **Chains** (`inference/routing/chain.py`): every model that qualifies, best first. A model that proves too slow on this computer goes to the end.

`north routing --task <id>` shows why each part ran on its model. Full description: ARCHITECTURE §8.2.

---

## 3. One Chain, Three Powers

**What:** every call walks its chain until a model answers. The power changes the order, never what the model must support.

| Power | Order |
|---|---|
| `eco` | cheapest first, above a quality floor |
| `cruise` (default) | each part's own profile |
| `sport` | most capable first |

Each kind of work (your tasks, checks, approvals, background) has its own row on the Settings page: Auto with a power, or one model you choose. A chosen model is the only one called; if it fails, the call stops.

**What moves the chain on:** a rate limit cools that model for the wait the provider named. A server error cools it for 0.5 s, doubled for each failure in a row, up to 60 s. No credit (402) rests the provider's paid models. When every model is cooling down, the router waits for the soonest one, up to 40 s, and then raises `AllModelsRateLimitedError`. The task then waits in the queue and continues when a model is back.

---

## 4. Catalog Refresh After an Error

**What:** on a retryable agent failure, `_maybe_refresh_catalog_background()` refreshes the model catalog in the background, at most once in 60 seconds.

**Why:** a 404 from a retired model ID is a signal that the local catalog is stale. Refreshing immediately means the next call uses current model IDs rather than continuing to hammer dead endpoints. The cooldown prevents a storm of refresh calls if many models fail in quick succession.

**Refresh at startup and in a loop:** `orchestrator/app.py` calls `refresh_catalog()` once explicitly during the lifespan startup before yielding to the server.  A background loop then sleeps for `inference_pool_refresh_interval_seconds` (default 180 s) between subsequent refreshes:

```python
# lifespan startup (orchestrator/app.py)
await deps.inference_router.refresh_catalog()   # immediate, before first request

# background loop (_pool_refresh_loop)
async def _pool_refresh_loop(deps) -> None:
    interval = settings.inference_pool_refresh_interval_seconds
    while True:
        await asyncio.sleep(interval)         # sleep first, then refresh
        await deps.inference_router.refresh_catalog()
```

**Error-triggered refresh** (with cooldown):

```python
async def _maybe_refresh_catalog_background(self) -> None:
    now = time.monotonic()
    if now - self._last_pool_refresh_at < POOL_REFRESH_COOLDOWN:
        return
    self._last_pool_refresh_at = now
    spawn(self._deps.inference_router.refresh_catalog(), name="pool_refresh")
```

---

## 5. EMA Tool Confidence Scoring

**What:** each tool north uses has a confidence score from 0.0 to 1.0, updated by an exponential moving average after every use.

**Why:** the old fixed-delta approach (`+0.05 / -0.03`) took ~27 successful uses to recover a low-scoring tool. EMA with a base alpha of 0.10 recovers in ~10 successful uses, giving recent behaviour much more weight. On consecutive failures the alpha grows so repeated failures lower confidence faster.

**Formula:**

```python
# base alpha on success; on consecutive failures alpha scales up:
# 0.10 -> 0.20 -> 0.40 (capped at 0.50)
alpha = 0.10 if was_helpful else min(0.50, 0.10 * 2 ** min(consecutive_failures, 2))
outcome = 1.0 if was_helpful else 0.0
new_confidence = clamp(alpha * outcome + (1 - alpha) * current_confidence, 0.0, 1.0)
```

**Persistence:** scores live in `~/.north/tools.db`. The read-modify-write runs in one atomic transaction (`BEGIN IMMEDIATE`) so two concurrent updates for the same (agent, tool) cannot clobber each other. On startup, four reliable tools (`bash`, `write_file`, `web_search`, `fetch_url`) are seeded at 0.80. Other tools start at 0.50.

**Effect on the agent loop:** the score is a hint about reliability. It never hides a tool. The tools a run starts with are chosen by meaning from the tool index, and all tools are offered when the index is unavailable.

---

## 6. Context Window Compaction with LLM Summarization

**What:** `agents/context_compaction.py:compact_if_needed()` monitors `tokens_in` before each ReAct iteration and summarizes old tool-call exchanges when usage exceeds 75% of the model's context window.

**Why:** long-running agents accumulate large tool outputs in their message history. Truncating naively loses important facts (file paths, error messages, function names). LLM summarization preserves the semantically important content while dramatically reducing token count.

**Algorithm:**

```
if tokens_in < context_window * 0.75:
    return                          # untouched, so the provider's prompt cache holds

exchanges = list of (assistant tool-call turn + tool result turns)
keep last N exchanges verbatim
summarize everything before them with a cheap model
replace old exchanges with one message:
  "## Earlier context (auto-compacted)\n<summary>"
```

The summary call is its own routing part (`<agent>:compact`), ranked cheapest-first, so it doesn't compete with the main agent call for the strongest model. Falls back to truncation-only if the summary call fails.

The size of the window comes from the model facts north downloaded. A run with `bash` gets a larger summary (1,000 tokens instead of 512), because command output is dense.

---

## 7. Real-Time Token Streaming via SSE

**What:** `complete_with_tools()` streams the model's text response token-by-token to an async callback, which emits `token` SSE events to every open interface (dashboard, TUI and CLI).

**Why:** without streaming, the client sees nothing until the full response is assembled server-side. Streaming gives the user progressive rendering. The response appears word by word as the model generates it, just like a native chat interface.

**Implementation:** `OpenAICompatibleProvider.complete_with_tools()` uses `httpx.AsyncClient.stream()` and processes each `data: {...}` SSE chunk. Text token deltas go to `token_callback` immediately. Tool call argument chunks are accumulated in a dict until `[DONE]`.

```python
async with self._client.stream("POST", "/chat/completions", json=body) as resp:
    async for raw_line in resp.aiter_lines():
        chunk = json.loads(raw_line[6:])          # strip "data: "
        delta = chunk["choices"][0]["delta"]
        if text_token := delta.get("content"):
            await token_callback(text_token)       # → SSE "token" event
        for tc in delta.get("tool_calls", []):
            tool_calls[tc["index"]]["arguments"] += tc["function"].get("arguments", "")
```

---

## 8. Episodic Memory Layer

**What:** a background consolidator (`memory/consolidator.py`) projects the ledger into `~/.north/episodic.db`, writing one summary per task with an embedding vector and an outcome (`success`/`failed`/`cancelled`). It is the single writer. Before each run, the 3 past episodes that match best are added to north's context, with failed and cancelled episodes labelled so they read as cautionary.

**Why:** a model has no memory between sessions. Without these notes, north would research the same companies again each time. A few notes give it continuity without the full ledger.

**Storage schema:**
```sql
CREATE TABLE episodes (
  id         TEXT PRIMARY KEY,
  task_id    TEXT,              -- one episode per task (upsert)
  domain     TEXT NOT NULL,     -- gates which agents may recall it
  outcome    TEXT NOT NULL,     -- success | failed | cancelled
  summary    TEXT NOT NULL,     -- "Task: <200 chars>\nResult: <500 chars>"
  embedding  TEXT,              -- JSON float array, null if embed failed
  timestamp  TEXT NOT NULL,
  updated_at TEXT
)
```

**Retrieval:** meaning (cosine with sqlite-vec) and words (FTS5) merged by reciprocal rank fusion, filtered to the requesting agent's permitted domains, with a small recency weight and maximal marginal relevance (docs/ARCHITECTURE.md Section 5.9); the words alone when embeddings are unavailable. Episodes are pruned on write by age only: rows older than 365 days are deleted. The row count is uncapped for now, so a full year of task history is retained and searched.

---

## 9. Structured Error Classification

**What:** `orchestrator/failure_handler.py:classify_error()` maps any Python exception to one of nine stable string tags before any retry or notification logic runs.

**Why:** without a tag, every error is one "failed" and the ledger cannot tell them apart.

**Tag taxonomy:** tags are assigned by ordered heuristics over the exception's type and message text, not a strict status-code table.

| Tag | Typical signals |
|---|---|
| `model_unavailable` | no model could answer, whatever the reason |
| `bad_request` | the provider rejects this request and answers others |
| `rate_limit` | 429 |
| `context_overflow` | 400 with "context length" in message |
| `timeout` | `TimeoutError`, or "timeout" in the message |
| `network` | `ConnectionError`, refused or unreachable |
| `parse_error` | malformed output from a model |
| `config_error` | a missing file, no permission, `AgentConfigError` |
| `logic_error` | everything else |

The tag is written to `LedgerEntry.error_type`. It is a label only: whether a task waits, retries or fails is decided by `inference.exceptions.missing_resource` and the failure handler (ARCHITECTURE §6.6).

---

## 10. asyncio.Event-Based Approval Waiting

**What:** `ApprovalStore.wait_for_decision()` suspends a coroutine on an `asyncio.Event` until the user responds to an approval card, rather than polling in a loop.

**Why:** a polling approach holds the event loop busy and adds 0–1 s latency to every approval. With `asyncio.Event`, zero CPU is consumed while waiting - the coroutine is simply suspended until the specific event fires.

**Before (polling):**
```python
for _ in range(300):
    await asyncio.sleep(1)                         # 300 wakeups, ~1 s latency
    if approval_store.get(card_id).status != "pending":
        break
```

**After (event-based):**
```python
card = await approval_store.wait_for_decision(card_id)
# wakes exactly when resolve() is called - zero CPU while waiting
```

**Implementation:** `ApprovalStore.add()` allocates a `asyncio.Event` per card. `resolve()` calls `event.set()`. `wait_for_decision()` awaits `event.wait()` with no timeout: a card waits until it is answered, and north reminds you of waiting cards instead of expiring them. Under load with many concurrent pending approvals (several tasks, each waiting for you), each coroutine is independently suspended with no shared state contention.

**Only for cards something is waiting on.** A card carrying prepared work is
non-blocking: the task ends, the card is written to `~/.north/approvals.db`, and
it is still there after a restart. Nothing awaits an event for it, so it has no
timeout - see ARCHITECTURE §9.8.

---

## 11. CI/CD Pipeline

**What:** `ci.yml` checks every change, `docker-publish.yml` publishes the image, and `pages.yml` publishes the site.

### `ci.yml`

Seven jobs run in parallel, on every pull request and on `main`:

| Job | Checks |
|---|---|
| Lint + format | `ruff check` and `ruff format --check` |
| Types | `mypy` on `inference/` and `architecture/` |
| Web | the dashboard's type check, build and Vitest tests |
| Architecture | module owners, import directions, edit scopes and packaging |
| Package | the built package holds what it needs, no development files, and starts from an empty folder |
| Test | the Python tests on Linux |
| Test, macOS | the same on macOS, where the sandbox tests really run |

A newer push stops the older run of the same branch, and each job has a time limit.

### `docker-publish.yml` - Build and Push

- **Multi-platform:** `linux/amd64` and `linux/arm64` built in a single `docker/build-push-action@v7` call via QEMU emulation (`docker/setup-qemu-action@v4`).
- **Layer cache:** `cache-from/cache-to: type=gha` reuses Docker layer cache across workflow runs via the GitHub Actions cache backend. After the first push, unchanged layers are never rebuilt.
- **SBOM + provenance:** `sbom: true` and `provenance: true` embed a software bill of materials and BuildKit provenance attestation directly in the image manifest.
- **SLSA attestation:** `actions/attest@v4` creates a GitHub Artifact Attestation signed with a GitHub-issued OIDC token. Verifiable with:
  ```bash
  gh attestation verify oci://ghcr.io/kushagrabainsla/north:latest \
    --owner Kushagrabainsla
  ```
- **Concurrency:** `cancel-in-progress: false` - a publish in flight on a tag is never interrupted.
- **Tagging:** branch name, `{{version}}`, `{{major}}.{{minor}}`, and `latest` (on default branch only) are all produced in a single metadata step.

---

## 12. BashTool: The Kernel Decides What Runs Without a Card

**What:** On macOS, `BashTool` runs under Seatbelt (`sandbox-exec`, `tools/specialized/_seatbelt.py`), chosen through `tools/specialized/_os_sandbox.py`, the one interface a Linux or Windows backend plugs into. A command is first tried under a **read-only profile**: every write, the network, and the credential directories (`~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.config`, `~/.north`) are refused by the kernel. A command that finishes there without being refused anything changed nothing, so it runs with no card, and that one run is its result. A refused, failed-to-start or slow (over 10 s) command goes to approval, and if approved runs again under the **workspace profile**: writes only inside the task's folder (the one north granted, which the model may only narrow), any folder outside it the command named in `write_outside` and the card showed, the temp directories and the usual tool caches; credential directories unreadable and unwritable. A task folder inside `~/.north` is opened for its own command only. A write the sandbox refused comes back saying how to ask with `write_outside`, and a safe-listed command that names one still asks. See CODING_STYLE §16.1.1 for the boundary.

**Why:** The check it replaced read the command's text (a list of safe prefixes) and was patched four times and still leaked, because a command's text does not say what it does. The kernel does not read the text.

**Limits:**
- A command that swallows the error (`touch x 2>/dev/null; echo done`) exits 0 under the read-only profile, so its output is returned without a card; it still changed nothing.
- The network of an approved command goes through north's own proxy (`tools/specialized/_egress.py`), which allows only package registries and code hosts, or the domains in `NORTH_SANDBOX_ALLOWED_DOMAINS`. A program that ignores the proxy settings cannot connect.
- Only one sandbox layer may be active: Docker (`sandbox.enabled`), when on, replaces Seatbelt, and an agent started inside north must have its own sandbox off (a nested profile fails with `sandbox_apply: Operation not permitted`).
- `sandbox-exec` is deprecated by Apple with no replacement.
- With no sandbox for the platform (today: anything but macOS) or `sandbox.os` off, there is no read-only proof: every command is described as an `Action` and ruled on by `ApprovalPolicy` as before. A bubblewrap backend is not built yet.

**Approval:** `describe()` reports the read-only proof as `Action.read_only`; `ApprovalPolicy` rules on that fact in every mode (see ARCHITECTURE §9.4). Anything else follows the mode: the safe list and replays in safe and autonomous, your rules and `MemoryDecider` in autonomous, yes in yolo, a card in ask.

**Setting:** `sandbox.os` (`os_sandbox_enabled`, default on).

The same approval flow is shared by every gated tool (`BashTool`, `WriteFileTool`, `GhTool`, and every tool north writes) through the one `UserInteraction` mediator (Section 14), so the tools never drift.

## 13. The Exact Change on the Card

**What:** a card shows what will really happen: the diff of a file, the command and its folder, the message and who gets it.

**Why:** approving "edit a file" is approving blind.

**How:** a tool splits each call in two. `describe()` works out the change without making it and returns an `Action` and the text of the card; `write_file` renders a unified diff there (`tools/_diff.py`). `run()` makes the change, and only after the approval layer said yes. What `describe()` prepared is what `run()` uses, so the card and the change cannot differ. Changes to a git repository come from a coding agent, and its card shows the diff of the finished, tested copy.

---

## 14. Unified User Interaction Mediator

**What:** `approval/interaction.py:UserInteraction` is the single path for every user-facing card: approvals, questions, and information. Tools, agents, and the orchestrator all go through it.

**Why:** the surface-then-await sequence used to be reimplemented in three places, which let them drift. For example, one path decided "approved" by matching a button label while another used the card status. One mediator removes the duplication and gives every card the same behavior.

**How:** for each card it asks `ApprovalPolicy` (which can resolve it, with a reason), registers the card in the `ApprovalStore`, emits the SSE event, fires the `Notifier`, and for decisions it waits in `wait_for_decision`. The decision is read from the card's `status` (approved or rejected), never from a button label. A card never expires; `timeout_rejected` survives only on cards from before that rule. Each caller passes only the dependencies it has: the orchestrator wires a notifier and a ledger audit hook, while tools and agents pass the stream manager.

---

## 15. Supervised Background Tasks

**What:** `utils/tasks.py:spawn(coro, *, name)` is the one way north launches a background coroutine it does not await.

**Why:** a bare `asyncio.create_task(...)` can be garbage-collected before it finishes, and any exception it raises vanishes silently. Several places had hand-rolled "create a task and attach a logging callback" code that did the same thing in slightly different ways.

**How:** `spawn` keeps a strong reference to the task until it completes and attaches a done-callback that logs any exception under the given name. Cancellation is logged at debug, not as an error. Re-indexing, episode recording, ledger writes, confidence recording, and pool refresh all use it.

---

## 16. Append-Only Prompts for the Provider Cache

**What:** within a run, each model call sends the previous call's prompt unchanged, plus what is new at the end. `inference/transcript.py:system_notes_in_place` is the one rule every provider (Codex, Anthropic, OpenAI-compatible) applies: only the opening system messages are the system prompt; a system message added mid-run is sent where it arrived, as a user note.

**Why:** providers serve a prompt from cache only up to its first changed token. On Codex the tool list comes first, then the conversation, so changing the tools or the system prompt mid-run loses the cache of the whole history. The Codex provider used to merge a mid-run note into its system prompt: the next call reused 2,816 of about 7,200 tokens. Sent in place, it reused 5,888 and 6,912 (`experiments/codex_prompt_cache/mid_run_note.py`).

On Codex the system prompt is the first message of the conversation, a developer message, and not the `instructions` field. Models from GPT-6.2 put that field after the conversation, where nothing is cached: `gpt-6.3-astra` left the whole system prompt unread on every call (2,934 of 12,662 tokens in the probe, 90 of 13,146 as a first message; `experiments/codex_prompt_cache/instructions_place.py`).

**How:** Codex caches only within the session named by the `session_id` header, which is the run id. History is not rewritten until the prompt nears the model's limit. The one known exception left is `find_tools` adding a tool mid-run: the tool list changes, and that call is uncached (3 of 98 later calls since Oct 18). Measurements: `experiments/codex_prompt_cache/` and its section in `experiments/README.md`.

---

## 17. What a Yes Covers

**What:** an answer to a card covers that one action. North asks once for each kind of action that sends, spends or leaves the sandbox what your answer covers, and keeps the reply as a rule: only this one, up to a number each day, all like it, or never (`approval/coverage.py`).

**Why:** a yes to a payment of 5 used to let one of 5,000 through, and a no to one person refused everybody.

**How:** code checks the rule before any model: the kind of action, the flow it was given in, today's count, and for a payment the amount. A payment gets a rule only when its button names exactly one amount. Without a rule, an old yes to something similar is evidence for the model and never enough by itself.

---

## 18. A Score That Cannot Peek

**What:** north guesses your answer to each card before you give it, and a page shows how often it was right in each area of your work (`approval/readiness.py`).

**Why:** autonomous mode answers for you, and nothing told you whether north knew you well enough.

**How:** a guess counts only when it was saved before your answer. Past decisions are guessed ten in one model call, each only from decisions older than the oldest of the ten. "Ready" needs yeses and noes, so always guessing one way never gets there. No code reads the score to allow anything.
