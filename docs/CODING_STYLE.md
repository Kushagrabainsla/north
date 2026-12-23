# north: Coding Style Guide
> For contributors and Claude Code. Read this in full before writing any code.

---

## Table of Contents

1. [Guiding Principles](#1-guiding-principles)
2. [SOLID Principles](#2-solid-principles)
3. [Design Patterns in north](#3-design-patterns-in-north)
4. [Clean Code Rules](#4-clean-code-rules)
5. [DRY: Don't Repeat Yourself](#5-dry-dont-repeat-yourself)
6. [Plug and Play: Interfaces First](#6-plug-and-play-interfaces-first)
7. [Modularity](#7-modularity)
8. [Project Structure](#8-project-structure)
9. [Python Style](#9-python-style)
10. [Async](#10-async)
11. [SQLite](#11-sqlite)
12. [FastAPI](#12-fastapi)
13. [Error Handling](#13-error-handling)
14. [Ledger Writes](#14-ledger-writes)
15. [Agents](#15-agents)
16. [Tools](#16-tools)
17. [Configuration](#17-configuration)
18. [Testing](#18-testing)
19. [Documentation](#19-documentation)
20. [Git](#20-git)
21. [Open Source Standards](#21-open-source-standards)
22. [What Not to Build](#22-what-not-to-build)
23. [Working with Claude Code](#23-working-with-claude-code)

Companion: [`docs/CLEAN_CODE.md`](CLEAN_CODE.md) - the general clean-code checklist behind Section 4.

---

## 1. Guiding Principles

These principles govern every line of code in north. When in doubt, come back here.

**Clean Code (Robert C. Martin)**
Code is clean if it can be understood easily by everyone on the team - read and enhanced by a developer other than its author. Code is read far more than it is written. Every function, class, and module must be immediately understandable without explanation. Names explain intent. Functions do one thing. Classes have one reason to change. The full checklist is [`docs/CLEAN_CODE.md`](CLEAN_CODE.md); Section 4 is how it applies here.

**SOLID**
The five object-oriented design principles that make code maintainable, extensible, and testable. Covered fully in Section 2.

**DRY: Don't Repeat Yourself**
Every piece of knowledge has a single, authoritative representation in the system. If you find yourself writing the same logic in two places, stop. Extract it. The duplication is telling you something is missing.

**Lean**
Write the least code that does the job well. Fix a cause with the smallest change that removes it, add no option, parameter, layer or abstraction that nothing needs yet, and delete in the same change whatever it leaves unused. Less code is less to read, to test and to keep right.

**Plug and Play**
Every layer of north can be swapped without touching other layers. The Orchestrator does not care which agents exist. Agents do not care which tools exist. Tools do not care which LLM is running. Interfaces enforce this boundary. Concrete implementations are wired once at startup.

**Modularity**
Each module owns one concept. It exposes a clean public interface and hides its implementation. You can understand, test, and replace a module without reading any other module.

**Symmetry**
Parallel things are built the same way: every mode, request kind and layer follows one shape, and every write has a matching read (set ↔ show, record ↔ list, create ↔ edit ↔ delete). An exception needs a reason in the code.

**Every Surface Shows the Same State**
The dashboard, TUI, CLI and Telegram read the same state from the same API; none keeps its own copy (such as a hard-coded list of modes). A change is not done until the dashboard shows it.

**General Solutions, No Edge-Case Branches**
Make the general solution reliable enough that it has no edge cases. Never add a separate branch for a rare case: one that needs it means the general solution is wrong, so fix that instead, or fix the bad data.

**Open Source First**
north is public. Every contributor should be able to read the codebase, understand it, and contribute without needing to ask questions. Clarity is more important than cleverness.

---

## 2. SOLID Principles

Every class and interface in north satisfies all five. The north-specific application of each:

### 2.1 SRP - Single Responsibility

One reason to change per class. If you describe a class with "and," split it. north's `InferenceRouter` selects models and refreshes pools; cost tracking lives in a separate `CostTracker`.

### 2.2 OCP - Open/Closed

Add behavior by adding a class, not by modifying an existing one. New tools subclass `Tool` and join the global catalog. No existing file changes.

```python
class LinkedInSearchTool(Tool):
    name = "linkedin_search"
    async def run(self, input: ToolInput) -> ToolOutput: ...
```

### 2.3 LSP - Liskov Substitution

Any concrete implementation must be fully substitutable for its ABC. Code written against `ContextStore` must work identically with `FileContextStore` or a future `DBContextStore`. Subclasses must not raise on methods the parent supports, narrow argument types, or widen return types.

### 2.4 ISP - Interface Segregation

Clients depend only on what they use. north splits the tool hierarchy:

```python
class Tool(ABC): ...                              # base: just run()
class AuthenticatedTool(Tool, ABC): ...           # adds validate_credentials()
class CacheableTool(Tool, ABC): ...               # adds get_cached/set_cached()
```

Each tool implements only the ABCs it needs. `WebSearchTool(Tool)`; `GmailTool(AuthenticatedTool)`; `MarketDataTool(AuthenticatedTool, CacheableTool)`.

### 2.5 DIP - Dependency Inversion

High-level modules depend on ABCs, not concretes. Dependencies are injected at the boundary, never instantiated inside.

```python
class Orchestrator:
    def __init__(self, ledger: LedgerWriter) -> None:
        self.ledger = ledger

orchestrator = Orchestrator(ledger=SQLiteLedgerWriter(db_path))  # wired once, at startup
```

The Orchestrator never knows whether the ledger is SQLite, Postgres, or an in-memory mock.

---

## 3. Design Patterns in north

Use these where they fit. Do not invent new structural patterns without a strong reason.

| Pattern | Where it lives in north |
|---------|-------------------------|
| **Strategy** | Every swappable interface: `ContextStore`, `LedgerWriter`, `InferenceRouter`, `Notifier`, `Tool`. Concrete chosen at startup; callers never see which one. |
| **Registry** | `AgentRegistry` and `ToolRegistry` discover members at runtime (filesystem walks and a global tool catalog). Adding a member requires no registry code change. |
| **Template Method** | The `Agent` ABC fixes the `run()` skeleton (load context → load tools → `_execute()` → format result). Subclasses override `_execute()` only. |
| **Repository** | `LedgerWriter`, `ContextStore`, `JobProcessor` expose domain methods; the storage engine (SQLite, files) is hidden behind them. |
| **Factory** | `AgentFactory` builds agents from a folder path. `CardFactory` picks the right card type from an `AgentResult`'s classification flags. |
| **Observer** | The Ledger is a passive observer: components fire-and-forget via `spawn(ledger.write(...), name=...)` (`utils/tasks.py`); the extraction pipeline reads new entries on its own loop. No pub/sub framework. |

---

## 4. Clean Code Rules

### 4.1 Functions Do One Thing

If you can meaningfully extract another function, the current one is doing too much. The Orchestrator's `process_task()` reads like a sentence: `classify_intent → check_north_star_alignment → build_execution_plan → execute_plan`. No step's logic lives inside the parent.

### 4.2 Names Explain Intent

Never use `handle`, `process`, `manage`, `do`, or `run` alone. Name the specific action: `classify_intent`, `run_agent_for_task`, `extract_context_deltas_from_ledger`.

### 4.3 Functions Are Short

If a function doesn't fit on one screen (~20–30 lines), split it.

### 4.4 Argument Count: Maximum Three

More than three arguments means the function is doing too much or related fields belong in a model. Wrong: `write_ledger_entry(source, task_id, agent, input, ...)`. Right: `write(self, entry: LedgerEntry)`.

### 4.5 No Comments That Explain What

If a comment explains *what* the code does, rename things until the code explains itself. Comments are reserved for *why* - a non-obvious constraint, a workaround, a surprising fact.

```python
# acceptable: explains why, not what
# OpenRouter returns Retry-After in seconds, not milliseconds
cooldown = int(error_headers.get("Retry-After", DEFAULT_COOLDOWN_SECONDS))
```

### 4.6 Classes Have One Reason to Change

Two reasons to change = two classes. See Section 2.1.

### 4.7 No Dead Code

Never leave commented-out code. Delete it. Git history preserves everything.

### 4.8 Avoid Negative Conditionals

Prefer positive predicates or extract to a named boolean. `if classification.is_consequential` beats `if not classification.is_not_trivial`.

### 4.9 Early Return Over Nesting

Return early on failure; do not nest the happy path. Reject invalid input, reject conflicts, reject anything that can't proceed - *then* run the success path at the bottom unindented.

### 4.10 No Flag Arguments

A boolean parameter that selects behaviour means the function does two things. Split it into two named functions and let the caller choose. Wrong: `run(payload, isolated=True)`. Right: `run_isolated(payload)` and `run_direct(payload)`.

### 4.11 Law of Demeter

A class talks to its direct collaborators only. `self._ledger.write(entry)` is fine; `self._deps.ledger.connection.execute(...)` is not - reaching through one object to get at another couples you to a structure you don't own.

### 4.12 Value Objects Over Primitives

When several primitives always travel together, or a `str` carries meaning a `str` can't enforce, give it a type. `LedgerFilters(task_id=..., limit=...)` beats four positional arguments; `ExecutionMode.SINGLE_TOOL` beats `"single_tool"`.

### 4.13 Boundary Conditions Live in One Place

Off-by-ones, empty collections, timeouts, and caps are where bugs hide. Encapsulate each in one named function or constant rather than re-deriving it at every call site.

### 4.14 Polymorphism Over Type Switches

An `if`/`elif` chain that branches on a kind is a class hierarchy or a dispatch table waiting to be written. A chain over *values* of one field is fine; a chain that grows a new branch every time a new kind is added is not.

### 4.15 The Full Checklist

Sections 4.1-4.14 are the rules this codebase enforces in review. The general checklist behind them - names, functions, comments, vertical structure, code smells - is `docs/CLEAN_CODE.md`. Read it once; come back to it when a change feels harder than it should be.

---

## 5. DRY: Don't Repeat Yourself

### 5.1 One Definition, Many Uses

Every piece of logic exists in exactly one place. SQLite connection setup with WAL pragmas lives in `utils/db.py:open_db_connection()`; `ledger/` and `jobs/` both import it. If you find yourself copy-pasting, extract.

**One home per concept in the dashboard.** Each thing (a setting, a connection, a kind of record) lives on exactly one page; another page links to it or reuses the same component, never a copy. Onboarding walks through those same components. **Why:** scattered, repeated controls drift apart and confuse. **How to apply:** before adding a panel, find the concept's home; move rather than duplicate.

**The dashboard shows everything; no channel replaces it.** Telegram and other channels may also tell you, but nothing goes only to them. **Why:** the dashboard is the one place you check. **How to apply:** never fix web clutter by sending an item elsewhere; give it one home on the dashboard.

**North shows a file; it never opens one.** A file's button reveals it in the file manager (Finder, Explorer, the Linux file manager); north never hands a file to an app. **Why:** a file an agent or the web made can run as a program when opened; you decide what to open. **How to apply:** offer "Show in Finder" (named for the OS), never "Open".

**One row of tabs per page.** A page never puts tabs inside tabs; each view is a tab on the same row. **Why:** nested tabs hide where a thing is. **How to apply:** if a tab needs its own tabs, make each of those a tab on the page instead.

**The dashboard speaks plain words.** A label, mode or button names what it does for you in everyday words, not the technique behind it: "Beat" (the lights jump with each beat) rather than "Pulse", "Mood" rather than "Spectrum". A choice says in one short line what picking it will do. **Why:** the dashboard is for the person using north, who should not need to know how a feature works to choose it. **How to apply:** before naming a control, say what it does to someone who has never seen north, and use those words.

**One UI kit: the same kind of thing looks the same everywhere.** Pages build from `web/src/kit.tsx`, styled only by `kit.css` (classes start with `kit-`); a page adds no list, row, button, tab, form, notice or status style of its own. The mapping:
- A list of things with the same facts (skills, tools, flows, tasks, sessions): `EntityTable`. A short list: `ListRow`. Files, sessions, devices as tiles: `CardGrid` + `EntityCard`.
- Buttons: `Button`. `primary` is the one main action on a page or form; `danger` removes something; `quiet` is an action inside a row. Several actions sit in an `ActionBar`: danger alone at the start, Cancel, then the primary last.
- Creating something: "+ New skill" (primary) in the page header. Deleting: a red "Delete" that always asks through `confirmDelete`; taking something away that can be added back (a key, a rule) says "Remove" and asks the same way.
- Forms: `EntityForm` with `Field`s; Enter submits; Cancel then Save.
- Views of one list or sections of one thing: `Tabs`. Search: `SearchField`. Both above a list sit in a `Toolbar`.
- What happened: `Notice` (`error` for failures, never the success colour). A state: `Status` (its colour is set by the word, the same on every page); a tag that is not a state: `Badge`.
- Loading and empty: `ResourceView`, or `Loading` and `Empty`; a page keeps its header while it loads.
- A view north makes (A2UI v0.9, `views/`) uses only the parts in `views/catalog.py`, each drawn by its kit part in `web/src/views.tsx`. A kit part a view should use is added to both.
**Why:** each page built its own: nine kinds of list row, four tab styles, delete buttons that were not red, errors shown in the success colour, and Approve and Reject in a different order on two pages. North's own views are drawn from the same set, so a view can only use what is here. **How to apply:** reach for the kit first; when a page needs something it lacks, add it to the kit for every page, never to the page.

**The README covers north, install and commands only.** Setup steps for a connection (Telegram, browser profiles, providers) live in dashboard onboarding, not the README. Every command row matches the CLI's real behavior and options. **Why:** setup docs in two places drift. **How to apply:** when a command or option changes, check its README row against `--help` and the code.

### 5.2 Shared Utilities Live in utils/

Logic used by more than one module lives in `utils/`; never re-implemented inline.

```
utils/
  db.py          <- open_db_connection()
  ids.py         <- generate_id(), generate_task_id()
  time.py        <- utcnow(), localnow(), now_epoch(), format_local()
  security.py    <- generate_secret(), load_secret(), verify_secret()
  prompts.py     <- load_prompt(path: str | Path) -> str
  tasks.py       <- spawn(coro, *, name)  # supervised fire-and-forget background task
```

### 5.2.1 Store Epochs, Show Local Time

Every instant is stored as a Unix epoch (seconds, UTC) - in SQLite as a `REAL`, never as
formatted text - and rendered in the user's local zone at the edges (CLI, TUI, API, tool
output, prompts) via `utils/time.py`. Anything a user says or reads is their local time; a
naive timestamp coming in means local, not UTC. Two things are not instants and are the
exceptions: a recurring schedule stores wall-clock hour/minute plus an IANA zone, which keeps
it fixed across a DST shift; a fact's "true from/until" is a calendar day, stored as
`YYYY-MM-DD` text and shown without a zone shift (`formatDay`).

**"Local" means the zone set on the Settings page, never the Mac's own.** Server, CLI,
dashboard and Telegram all show times in it: `utils/time.py` helpers (`epoch_to_local`,
`local_timezone`) on the Python side, `formatDateTime`/`timeAgo` in the dashboard. Never a
bare `.astimezone()` or `toLocaleString()` without the zone.

### 5.3 Prompts Are Files, Not Strings

Every LLM prompt is a markdown file under `resources/prompts/`, loaded via `utils.prompts.load_prompt()`. No prompt string is hardcoded in Python. Shared base prompts are loaded and extended; never duplicated.

### 5.4 Models Are Defined Once

Every Pydantic model is defined once in its module's `models.py`. Other modules import the canonical type - they never redefine a shape that already exists. `from ledger import LedgerEntry`, not `class TaskLedgerEntry(BaseModel): ...` somewhere else.

### 5.5 Enums Replace All Repeated Strings

Any string that appears in more than one file is an enum, defined once and imported. The canonical example is `LedgerSource` (Section 4.3 of the README) and `LedgerStatus`, both in `ledger/models.py`:

```python
class LedgerSource(str, Enum):
    PROMPT = "prompt"
    MIC = "mic"
    CRON = "cron"
    AGENT = "agent"
    ASYNC = "async"
    SYSTEM = "system"
    MANUAL_INJECTION = "manual_injection"
    INFERENCE_ROUTER = "inference_router"
    APPROVAL = "approval"
    WEBHOOK = "webhook"
    CLARIFICATION = "clarification"
    FLOW = "flow"

class LedgerStatus(str, Enum):
    COMPLETED = "completed"
    PENDING = "pending"
    FAILED = "failed"
    APPROVED = "approved"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    AWAITING_INPUT = "awaiting_input"
```

---

## 6. Plug and Play: Interfaces First

### 6.1 The Full Interface Map

These abstract base classes must exist. Every concrete implementation fulfills exactly one of these. No other component depends on a concrete class directly.

```
memory/base.py         ContextStore      <- FileContextStore (v1), DBContextStore (future)
memory/base.py         MemoryGateway     <- LocalMemoryGateway (single gated read path)
ledger/base.py         LedgerWriter      <- SQLiteLedgerWriter
inference/base.py      InferenceRouter   <- ModelDispatcher (multi-provider)
approval/base.py       Notifier          <- TerminalNotifier (default), TelegramNotifier
tools/base.py          Tool              <- WebSearchTool, WriteFileTool, BashTool, GhTool, etc.
agents/base.py         Agent             <- LLMAgent / AgenticLLMAgent <- NorthAgent (the one agent, §15)
jobs/base.py           JobProcessor      <- SQLiteJobProcessor
```

### 6.2 Interfaces Are Small and Focused

Each ABC declares only the methods every implementation must support. Optional behavior splits into additional ABCs (ISP, Section 2.4). The `search()` placeholder on `ContextStore` is intentional - it raises in v1's `FileContextStore` and gets a real implementation in `DBContextStore` later. See README Section 5.2 for the canonical definition.

### 6.3 Dependency Injection at the Boundary

Concrete implementations are wired once in `config/dependencies.py`. No module instantiates its own dependencies - everything goes in via constructors.

```python
# config/dependencies.py
@dataclass
class Dependencies:
    context_store: ContextStore
    ledger: LedgerWriter
    inference_router: InferenceRouter
    notifier: Notifier
    job_processor: JobProcessor

def build_production_dependencies() -> Dependencies:
    return Dependencies(
        context_store=FileContextStore(settings.north_home / "context"),
        ledger=SQLiteLedgerWriter(settings.north_home / "ledger.db"),
        inference_router=build_router(openrouter_api_key=settings.openrouter_api_key),
        notifier=TerminalNotifier(),
        job_processor=SQLiteJobProcessor(settings.north_home / "jobs.db"),
    )

# Test wiring lives in tests/conftest.py as build_test_dependencies(tmp_path).
# It builds the same Dependencies with temp-dir stores and a MockInferenceRouter.
```

Swapping any backend (e.g. `FileContextStore` → `DBContextStore`) is one line.

### 6.4 Agents Are Discovered, Not Registered

The Orchestrator scans `/agents` at startup. A valid agent folder contains `config.yaml` and `agent.py`. Adding an agent = adding a folder. The registry exposes `get(name)`, `all()`, and `for_domain(domain)`. No registry code changes when agents come or go.

An agent that is only a prompt is a skill on north. North is the one agent: a specialism is a skill, and coding goes to the installed coding agents.

### 6.5 Tools Are Discovered from the Filesystem

`ToolRegistry` (`tools/registry.py`) auto-discovers every `Tool` subclass by walking the
tool package directories - it does **not** read a hand-maintained graph dict. Adding a tool
is adding a file:

```
tools/
  universal/    <- general-purpose tools (write_file, web_search, scheduling, etc.)
  specialized/  <- integration and execution tools (bash, gh, screen_brightness, etc.)
```

Both directories feed one global catalog. At task start, semantic retrieval selects a
small relevant subset using the task, role, selected skills, and current plan; exact tool
mentions, the loop controls and the four most-used tools (`bash`, `write_file`, `fetch_url`,
`web_search`) are always loaded. A call to a registered tool that was not loaded loads it and
runs it, with the same gates. A flow step's tool list is a contract: neither rule widens it.
The list is the skill's tools plus `read_tool_output` (`flows.validation.STEP_TOOLS`). A flow
is rejected if its step text (skill description, body or step instructions) names a tool the
step cannot use; a retired name counts as its replacement.
`find_tools` lets the running agent search the catalog by what a tool does. Confidence affects
ranking, not eligibility. No agent configuration or registry code changes when tools come or go.

---

## 7. Modularity

### 7.1 Module Boundaries Are Hard

A module never reaches into another module's internals. It calls only the public interface declared in `__init__.py`.

```python
# wrong: reaching into ledger internals
from ledger.sqlite_writer import _build_insert_sql
from ledger.schema import SOURCE_MAPPING

# correct: public interface only
from ledger import LedgerWriter, LedgerEntry, LedgerSource
```

### 7.2 Every Module Has an Explicit Public Interface

Every module directory has an `__init__.py` that declares exactly what is public. Anything not listed in `__all__` is private.

```python
# ledger/__init__.py
from ledger.base import LedgerWriter
from ledger.models import LedgerEntry, LedgerSource, LedgerStatus
from ledger.exceptions import LedgerWriteError, LedgerReadError

__all__ = [
    "LedgerWriter",
    "LedgerEntry",
    "LedgerSource",
    "LedgerStatus",
    "LedgerWriteError",
    "LedgerReadError",
]
```

### 7.3 One Decision, One Place

Whether north acts without asking is decided in exactly one place:
`ApprovalPolicy.rule()` in `approval/policy.py`. Nothing else may branch on the
approval mode to answer that question.

It was previously decided in seven - two short-circuits inside `bash`, one each
in `git` and `patch_file`, and three tiers in `JudgementFilter`. They drifted:
the model-backed tier had no mode check at all, so it auto-approved in
`interactive`, the default. No file could answer "what does north do without
asking me?"

**The split: a tool describes, the approval layer decides.** `Tool.execute()`
puts every call that changes something to `Approvals.decide()` before `run()`;
a tool only overrides `describe()`, and one that does not is still gated.

```python
# correct - the tool reports facts about the call
async def describe(self, input: ToolInput) -> Request | None:
    command = input.params.get("command")
    if not command:
        return None  # will not act
    safe = self._safety_inspector.is_instantly_safe(command)
    return Request(
        action=Action(agent="bash", kind=ActionKind.SHELL_COMMAND, summary=command,
                      command=command, read_only=safe, mutating=not safe),
        title="Shell Command - Approval Required",
        message=f"```\n{command}\n```",
    )

# wrong - the tool deciding what its own facts mean
if self._mode() in (ApprovalMode.AUTO, ApprovalMode.AUTONOMOUS):
    if self._unattended.approves_command(command):
        return ApprovalDecision.APPROVED
```

A tool keeps the knowledge that is genuinely its own - bash knows whether a
command chains, git knows whether an action mutates, patch_file knows whether a
path is inside the workspace - and expresses it as fields on an `Action`. It
does not read the mode, hold an allowlist, or reach a verdict.

Two consequences worth keeping:

- **Rules key on facts, never on an agent's name.** A hardcoded list of names
  only protects what somebody remembered to add to it, so every new agent starts
  out unprotected. `carries_work=True` is a property of the card; being called
  `job` is not.
- **Every ruling names the rule that produced it,** and an action allowed
  without asking still leaves a resolved card behind. An auto-approval nobody
  can see is indistinguishable from one that never happened.

**The four modes:**

- **Ask**: read-only runs; every mutating action asks.
- **Safe** (was `auto`): read-only, safe mutating actions and exact replays of the user's past answers run; everything else asks.
- **Autonomous**: never asks; a model given the user's memory as context always gives the answer that best fits the user. It follows the Approvals row of the Models panel. The deterministic tiers (read-only, north's notes, your rules, the safe list, exact replays) decide first; the model decides the rest. Only if the model cannot decide (an error, an unreadable reply, an abstention) does a card wait for the user. If no model could answer at all, the request waits for the model, and north asks again: that is a fault to correct, not a question for the user.
  Autonomous decides from memory only: an action that leaves the sandbox or the workspace (a push, a new host) is allowed only when a fact the user stated covers it. With no covering fact the model abstains and a card waits - it never guesses yes. Facts written by a worker, a repo or a tool never authorize anything.
  The model also reads the user's messages in the chat session, as trusted; a message covers an action as a fact does. North's answers are never read. In a chat run, a no is a card with its reason, which the user can overrule. In any other run, a no is final, until 3 in one task: then the task asks.
- **YOLO**: never asks; every approval is yes and every question gets the affirmative answer.

**Why:** each mode must mean one thing the user can predict.
**How to apply:** old mode names stay as aliases; autonomous logs every decision with its reason and the memory it used. Every decided card names who decided it. You can overrule any decision north took: the card keeps both, memory learns yours, and nothing re-runs.

**What a decision covers:**

- A remembered answer replays only the exact action: its facts as written (case and quoting kept), its folder or repository, and for a file write its content. A send, a spend, or a change to north's own autonomy or settings is never replayed, and below yolo only a person decides it.
- **An answer covers what you say it covers.** After you answer a card that sends, spends or leaves the sandbox, north asks once for each kind of action what the answer covers (`approval/coverage.py`): only that one, more like it up to a daily number (and an amount, for a payment), or never. That is a rule: checked in code before any model, held in the flow it was given in, listed on the Memory page. "Never" holds in every flow, and in Safe too. With no rule, an old yes or no to a similar action is something the model reads, with your reason; for a payment, or a kind you can make a rule for, an old yes is never the cover.
  **Why:** one yes to a payment of 5 let 5000 through, and one no to a person refused everybody (issue #174).
  **How to apply:** a tool names the kind (`Action.kind_of`) and the amount if it can read exactly one (`Action.amount`); it never decides what an answer covers.
- **The meter shows, and decides nothing.** In Ask and Safe, north guesses your answer to each card before you give it (`approval/readiness.py`), and its own page, opened from Settings, shows how often it was right, for each area of work. No code may read the score to allow an action or change the mode. A guess is never shown before the answer, a past decision is guessed only from older ones (several in one call, all from the decisions older than the oldest of them), and an answer to a practice question never covers an action.
  **Why:** you should turn on Autonomous when north knows you, and nothing told you whether it does (issue #174). A score that also gave permission would reward guessing yes.
- A send or a spend is what a tool states on its `Action` (`reaches_third_party`, `spends_money`): the browser reads it from the page, `gh` knows which actions post, a tool north wrote declares it, an MCP tool states what north read one time from its definition (`tools/specialized/mcp_readings.py`). North never guesses it from words in the action's text. A shell command states neither; a card or the memory decider judges it.
- A "no" holds for the rest of the task: any later action on a path the rejected action named, reads included, is refused, and the agent is told you said no.
- A tool north wrote for itself goes through the gate on every call; its own code cannot mark it harmless. The one exception is a call it declares read-only (`read_only_when`) while it runs in its own process under the OS sandbox (`tools/learned_remote.py`): there it gets only its declared secrets and cannot reach north's home or the credential folders, so the harm M5 showed cannot happen. Without the sandbox, every call is a change.
- A tool north writes runs in its own process and Python environment, with the packages it names, each pinned to one version (PEP 723, `tools/learned_env.py`). North never imports its code and its own environment never changes.
- North's own tools do not edit files inside a git repository: `write_file` there, and shell commands that recognisably edit files there (`sed -i`, redirection or `tee` into a file), are refused and pointed at `coding_agent`, which works in an isolated copy and runs the tests. The OS sandbox holds this for every other program: a command run in a repository can write only `.git`, what git ignores, and what tools generate. Git itself is exempt, since committing and shipping are how a change leaves.
- A step that must happen does not depend on the model remembering it. A tool states it in `before_task_ends`, and the task does not end until it has answered: in a repository, a coding agent has been asked, and a finished change has been read once by the other one.
- A task with no chosen folder is told so, and asks which folder the user means instead of guessing a path or calling its own folder theirs.
- **Your own controls act as you.** A control you operate yourself on the dashboard (a light's switch, slider, colour or music sync on a panel) does what you set at once, with no approval card: the person deciding is you. North.log notes each change. A change north makes for you, from chat or a flow, still goes through `Tool.execute` and asks as your mode says.
- **A panel north made acts as you, and shows a risky call first.** A part you use on a view (`web/views.py`) calls its tool through `Tool.execute_for_you`, with no card, and north.log notes it. North wrote the panel, so a button can say one thing and do another: a call that `approval.policy.needs_your_confirmation` names (a send, a spend, a delete, a push, a command, a change to north) comes back with its exact values, and runs only when you confirm that very call. A view's own arguments stay on the server; the page sends only the values it binds.
- **One card per requirement.** Whatever an agent needs from you to do one thing (delete a file, submit one application) is asked on one card, by the approval layer. An agent never asks on a card of its own and then has the tool ask again: it calls the tool, which asks; or, when the thing takes several calls, it asks once naming each exact call, and those calls then run without another card. A call that differs from what you approved is another requirement and asks.

**Why:** the issue #76 test found each broken: replays covered other files, repositories and commands; north switched itself to yolo; a rejected read was done with another tool; a learned tool printed north's secret; north edited a repository with `sed`; an agent guessed a repository path; an approved "Delete old_safe.log" card was followed by bash asking again, and one delete took three cards (A14). A word list that guessed sends marked `cat docs/order.md` and `cd ~/.local/share/...` as one, and each was refused the second time in its task. A card for every move of a light's slider would make the control unusable in ask mode, and would ask you about your own click.
**How to apply:** tools report these as facts on their `Action` (paths, repository, content); `ApprovalPolicy` and `Approvals` enforce them, never the tool.

**One layer per concern.** Approvals, execution, memory, capabilities, inference and channels each have one layer with one entry point; nothing outside it re-implements or bypasses it.
**Why:** fewer parts; every behaviour has one place to read and fix.
**How to apply:** new code calls the layer's entry point; an architecture test fails on a bypass.

### 7.4 Standard Module Layout

Every module follows the same internal structure. This makes every module immediately predictable.

```
{module}/
  __init__.py        <- public interface: exports and __all__
  base.py            <- abstract interface (ABC) for swappable modules
  models.py          <- Pydantic models and enums owned by this module
  exceptions.py      <- custom exception classes for this module
  {implementation}.py   <- concrete implementation(s)
```

Full layout for every module in north:

```
ledger/
  __init__.py
  base.py            <- LedgerWriter (ABC)
  models.py          <- LedgerEntry, LedgerSource, LedgerStatus
  exceptions.py      <- LedgerWriteError, LedgerReadError
  sqlite_writer.py   <- SQLiteLedgerWriter

memory/
  __init__.py
  base.py            <- ContextStore (ABC) + MemoryGateway (ABC)
  models.py          <- ContextDocument, MemoryPrincipal, MemoryContext
  gateway.py         <- LocalMemoryGateway (single gated read path)
  exceptions.py      <- ContextReadError, ContextWriteError
  documents.py       <- FileContextStore
  facts.py           <- atomic fact store (per-fact embeddings)
  episodic.py        <- episodic memory layer
  embeddings.py      <- semantic search / cosine-similarity index
  extraction.py      <- ledger → context extraction pipeline
  consolidator.py    <- ledger → episodic memory (single writer)
  injection.py       <- manual context injection

context/
  __init__.py
  repo_instructions.py <- loads AGENTS.md / CLAUDE.md / .cursorrules for a workspace

inference/
  __init__.py
  base.py            <- InferenceRouter (ABC)
  models.py          <- CompletionRequest, ModelGroup, InferenceRecord, CostSummary
  exceptions.py      <- AllModelsRateLimitedError, ContextTooLargeError, PoolRefreshError
  constants.py       <- quality tiers and tuning constants
  capability.py      <- ModelCapability, ModelInfo, quality_from_cost
  provider.py        <- Provider (Protocol)
  dispatcher.py      <- ModelDispatcher (multi-provider router)
  routing.py         <- strategy-aware model ordering
  cooldowns.py       <- per-model rate-limit cooldown tracking
  factory.py         <- build_router()
  cost_tracker.py    <- CostTracker (InferenceRouter decorator)
  providers/
    openai_compat.py <- OpenAICompatibleProvider (base class for OpenAI-format providers)
    openrouter.py    <- OpenRouter provider
    groq.py          <- Groq provider
    gemini.py        <- Gemini provider

approval/
  __init__.py
  base.py             <- Notifier (ABC)
  models.py           <- Card (+ Card.new), CardField, CardType, ApprovalDecision
  exceptions.py       <- NotificationError
  terminal.py         <- TerminalNotifier (default)
  batching.py         <- BatchingNotifier (one alert per batch of prepared work)
  interaction.py      <- UserInteraction (single path for approval/question/information cards)
  callback_server.py  <- FastAPI app on port 8001
  store.py            <- ApprovalStore (card registry, SQLite-backed)
  policy.py           <- ApprovalPolicy: the ONE decision point (see 7.4)
  unattended.py       <- UnattendedPolicy (the deterministic safe subset)
  decider.py          <- MemoryDecider: how autonomous decides, from the user's memory

agents/
  __init__.py
  base.py              <- Agent (ABC)
  models.py            <- AgentPayload, AgentResult, AgentConfig
  exceptions.py        <- AgentNotFoundError, AgentConfigError, AgentOutputParseError
  constants.py         <- agent tuning constants (iteration caps, tool-result limits)
  schemas.py           <- ASK_USER_SCHEMA, REQUEST_APPROVAL_SCHEMA, FIND_TOOLS_SCHEMA
  registry.py          <- AgentRegistry (folder discovery)
  llm_agent.py         <- LLMAgent (single-call base)
  agentic_llm_agent.py <- AgenticLLMAgent (ReAct loop, native function calling)
  context_compaction.py <- token-aware history compaction
  north/               <- the one agent (§15); a specialism is a skill, not a folder here
    agent.py           <- NorthAgent
    config.yaml
    prompts/

tools/
  __init__.py
  base.py            <- Tool, AuthenticatedTool, CacheableTool
  models.py          <- ToolInput, ToolOutput, ConfidenceScore
  exceptions.py      <- ToolExecutionError, ToolAuthError
  registry.py        <- ToolRegistry (filesystem discovery + global catalog)
  tool_index.py      <- tool metadata index
  confidence.py      <- ConfidenceTracker (EMA scoring)
  _path.py           <- shared path-safety helpers
  universal/         <- general-purpose tool implementations
  specialized/       <- integration and execution tool implementations

orchestrator/
  __init__.py
  models.py          <- TaskRequest, TaskResponse, ExecutionPlan, IntentClassification
  exceptions.py      <- OrchestratorError, NorthStarConflictError, RoutingError
  constants.py       <- orchestrator tuning constants
  orchestrator.py    <- Orchestrator
  task_intent.py     <- what a task's words say: risky (goal check), repo overview
  north_star.py      <- NorthStarChecker
  task_context.py    <- TaskContextStore
  failure_handler.py <- FailureHandler
  stream.py          <- EventStreamManager (SSE event stream)
  app.py             <- FastAPI app + lifespan (background tasks)
  api_router.py      <- REST routes (secret-gated APIRouter)

jobs/
  __init__.py
  base.py            <- JobProcessor (ABC)
  models.py          <- Job, JobStatus, JobType
  exceptions.py      <- JobNotFoundError, JobProcessingError
  sqlite_processor.py <- SQLiteJobProcessor
  scheduler.py       <- CronScheduler

utils/
  db.py              <- open_db_connection()
  ids.py             <- generate_id(), generate_task_id()
  time.py            <- epoch/local conversion: now_epoch(), epoch_to_local(), format_local()
  security.py        <- generate_secret(), load_secret(), verify_secret()
  prompts.py         <- load_prompt()
  net.py             <- SSRF-safe HTTP helpers
  text.py            <- shared text helpers
  math.py            <- shared numeric helpers (EMA, clamps)
  logging.py         <- logging setup
  version.py         <- NORTH_VERSION

config/
  settings.py        <- Settings (BaseSettings)
  dependencies.py    <- Dependencies, build_production_dependencies()

cli/
  main.py            <- Typer app, all commands in one file
  tui.py             <- Textual TUI client
  _client.py         <- HTTP client for the local server
  _server.py         <- server lifecycle helpers
  _task_stream.py    <- live view of one task's SSE stream
  formatting.py      <- tables and text rendering shared by main.py and tui.py

tests/
  unit/
  integration/
  conftest.py        <- shared pytest fixtures
```

### 7.5 Each Mechanism Has One Home

A mechanism - asking you before an action, recording what ran, reaching you,
pricing a model call, finding a path, checking that a dependency works - is
built in one module, and every other module uses that module's interface for
it. No other module keeps its own copy of it, its own shortcut around it, or its
own memory of what it decided. When a caller needs the mechanism to behave
differently, the change goes into its home, as an option or a fact the home
accepts, never into a local workaround in the caller.

A module still keeps the knowledge only it has, and hands it to the
mechanism's home as facts. The coding-agent module knows whether Codex is
installed; the approval layer decides what that means for a card. The browser
knows which site a call lands on; the approval layer decides whether you are
asked and remembers your answer.

```python
# wrong: a tool deciding when it asks, from its own memory of what you approved
def mutates(self, params):
    return not self._approved_in_task(params)  # the browser's own per-task site list

# wrong: each tool taught on its own not to raise a card for a call it cannot run
async def describe(self, input):
    if await self._cannot_test(input.params):  # create_skill's own copy of the rule
        return None

# correct: the tool states facts; the approval layer decides, once, for every tool
async def describe(self, input) -> Request: ...   # what the call does, where, on what
async def unavailable(self, input) -> str: ...    # why it cannot run here, or ""
```

**Why:** in the issue #76 test the browser kept its own list of the sites you
had approved and promised "won't ask again" while asking on every page (W7),
and a tool that could not run raised a card anyway unless it had been taught
not to: create_skill was taught (M6), coding_agent was not, so you approved
asking a Codex that was not installed (M22). A mechanism with two homes drifts,
and a fix made in one copy leaves the others broken.

### 7.6 The Model Knows a Secret by Its Name Only

A key or password you give north for its tools lives in one store,
`config/secret_store.py`, in north's home and readable only by you. You add,
replace and remove secrets on the dashboard (Settings, Secrets); no tool can.
North asks for one with `request_secret`: a card with a password field, which
the dashboard saves to the store. A reply typed anywhere else is dropped, and no
approval mode answers the card for you. The model works with a secret's name
and never sees, writes or passes its value. A tool that needs one declares it, and the approval card says so; it
reads the value at the last step, inside its own `run()`. North releases a value
only to a tool that declared it, and takes every stored value back out of what
any tool returns before the model reads it.

```python
from config.secret_store import secret

class ForecastTool(Tool):
    uses_secrets = ("openweather",)  # shown on the card that approves the tool

    async def run(self, input: ToolInput) -> ToolOutput:
        key = secret("openweather")  # refused for a name the tool did not declare
```

**Why:** the model reads pages, files and tool output that anyone may have
written, so a value it can see is a value a page can ask it to send elsewhere.
Meta's Muse works the same way: its agent never sees the user's passwords, and
a separate agent, Sentinel, approves what leaves the machine. Custom tools had no
place for a key at all, so the guide told the model to stop and give up.

---

## 8. Project Structure

Follow the layout in Section 7.4 exactly. Do not create new top-level directories without a spec update.

---

## 9. Python Style

### 9.1 Formatting and Linting

- Formatter: `ruff format`
- Linter: `ruff check`
- Line length: 100 characters
- Always run both before committing

```toml
# pyproject.toml
[tool.ruff]
line-length = 100
target-version = "py312"

[tool.ruff.lint]
select = ["E", "F", "I", "UP", "B", "C4", "PIE", "SIM"]

[tool.ruff.lint.per-file-ignores]
"tests/**" = ["S101"]   # allow assert in tests
```

### 9.2 Type Hints on Everything

All function signatures have type hints. Return types are always declared. Use `from __future__ import annotations` at the top of every file for forward references.

```python
from __future__ import annotations

# correct
async def classify_intent(prompt: str) -> IntentClassification: ...
def get_agent(name: str) -> Agent | None: ...
async def write(self, entry: LedgerEntry) -> str: ...

# wrong
async def classify_intent(prompt): ...
def get_agent(name): ...
```

Hints are load-bearing, not decoration: CI type-checks `inference/` with mypy, and that list grows as each package is cleared. An annotation you contradict at the call site is a crash waiting to happen — a `str` passed where a `ModelCapability` was declared once broke every task at the planner while ruff and the full test suite stayed green.

### 9.3 Naming Conventions

| Kind | Convention | Example |
|------|-----------|---------|
| Functions and methods | `snake_case` | `classify_intent` |
| Variables | `snake_case` | `task_id` |
| Classes | `PascalCase` | `LedgerWriter` |
| Abstract interfaces | `PascalCase`, no prefix | `ContextStore` not `IContextStore` |
| Constants | `UPPER_SNAKE_CASE` | `DEFAULT_TIMEOUT_SECONDS` |
| Private methods/attributes | `_leading_underscore` | `_load_agents` |
| Files | `snake_case.py` | `sqlite_writer.py` |
| Enums | `PascalCase` class, `UPPER_SNAKE_CASE` members | `LedgerSource.AGENT` |

### 9.4 Import Order

```python
from __future__ import annotations

# 1. standard library
import asyncio
import importlib
import sqlite3
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal

# 2. third-party
import httpx
import yaml
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel

# 3. local: always from the module's public __init__.py
from agents import Agent, AgentPayload, AgentResult
from config.settings import settings
from ledger import LedgerEntry, LedgerSource, LedgerStatus, LedgerWriter
from utils.ids import generate_task_id
```

No wildcard imports. Ever.

### 9.5 String Formatting

f-strings only. Not `.format()`, not `%`.

```python
# correct
message = f"Agent {agent.name} completed task {task_id} in {elapsed:.2f}s"

# wrong
message = "Agent {} completed task {} in {}s".format(agent.name, task_id, elapsed)
```

### 9.6 No Magic Values

Every meaningful string or number is a named constant or enum. Defined once, imported everywhere.

```python
# config/settings.py or the relevant module's models.py
DEFAULT_AGENT_READ_TIMEOUT_SECONDS: int = 30
CONFIDENCE_AUTO_APPROVE_THRESHOLD: float = 0.8
TASK_CLEANUP_COMPLETED_DAYS: int = 365

# wrong: magic values inline
await asyncio.wait_for(coro, timeout=30)
if rule.confidence >= 0.8:
conn.execute("DELETE FROM tasks WHERE age > 7")
```

### 9.7 Dataclasses for Value Objects, Pydantic for I/O

Use `@dataclass` for internal value objects with no validation. Use `BaseModel` for anything that crosses a boundary (API, database, file).

```python
# internal value object: dataclass
@dataclass
class ExecutionPlan:
    task_id: str
    agents: list[str]
    parallel_groups: list[list[str]]
    dependencies: dict[str, list[str]]

# API boundary: Pydantic
class TaskRequest(BaseModel):
    prompt: str
    source: LedgerSource = LedgerSource.PROMPT

class TaskResponse(BaseModel):
    task_id: str
    status: str
```

---

## 10. Async

### 10.1 All I/O is Async

Every database call, HTTP call, file read, and file write uses `async/await`. Never use synchronous I/O in an async context.

```python
# correct
async def read_context_document(document: str) -> str:
    return await asyncio.to_thread(_sync_read, document)

# wrong: blocks the event loop
def read_context_document(document: str) -> str:
    with open(document) as f:
        return f.read()
```

### 10.2 Parallel Agents

```python
agent_results = await asyncio.gather(
    *[agent.run(payload) for agent in agents_in_group],
    return_exceptions=True,
)

# handle results including partial failures
for agent, result in zip(agents_in_group, agent_results):
    if isinstance(result, Exception):
        await handle_agent_failure(agent, result, task_id)
    else:
        await task_context.write(task_id, agent.name, result)
```

### 10.3 Never Block the Event Loop

Wrap synchronous blocking calls with `asyncio.to_thread()`.

```python
result = await asyncio.to_thread(sync_blocking_call, arg1, arg2)
```

### 10.4 Background Tasks in Lifespan

```python
@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    tasks = [
        asyncio.create_task(job_processor.run(), name="job_processor"),
        asyncio.create_task(extraction_pipeline.run(), name="extraction_pipeline"),
    ]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
```

### 10.5 Always Handle asyncio.gather Exceptions

`asyncio.gather` with `return_exceptions=True` prevents one agent failure from cancelling all other agents. Always use `return_exceptions=True` when running multiple independent coroutines.

---

## 11. SQLite

### 11.1 One Connection Helper, Used Everywhere

```python
# utils/db.py: defined once
def open_db_connection(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.row_factory = sqlite3.Row
    return conn
```

### 11.2 Raw SQL, Parameterized Always

No ORM. Raw SQL. Always use `?` placeholders.

```python
# correct
conn.execute(
    "SELECT * FROM ledger WHERE agent = ? AND status = ? ORDER BY created_at DESC LIMIT ?",
    (agent_name, LedgerStatus.COMPLETED, limit),
)

# wrong: SQL injection risk
conn.execute(f"SELECT * FROM ledger WHERE agent = '{agent_name}'")
```

### 11.3 Context Managers for Transactions

```python
with open_db_connection(db_path) as conn:
    conn.execute("INSERT INTO ledger VALUES (?, ?, ?, ?)", values)
    # auto-commits on exit, auto-rollbacks on exception
```

### 11.4 Each Store Owns Its Schema

There is no central migrations module. Each SQLite-backed store creates and evolves its own
schema at construction time using idempotent `CREATE TABLE IF NOT EXISTS` (and additive
`ALTER TABLE` guarded by a column check). This keeps each store self-contained - the store
that owns a table owns its schema.

```python
# ledger/sqlite_writer.py - schema set up once, on construction
def _ensure_schema(self) -> None:
    with open_db_connection(self._db_path) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ledger ("
            "  id TEXT PRIMARY KEY, source TEXT, task_id TEXT, ...)"
        )
```

Stores that follow this pattern: `ledger/sqlite_writer.py`, `jobs/sqlite_processor.py`,
`jobs/cron_store.py`, `context/{fact_store,episodic,embedding_index}.py`.
`open_db_connection()` in `utils/db.py` is the single connection helper (WAL pragmas, row
factory) used by all of them.

If a future change needs cross-store versioned migrations, introduce a real `utils/migrations.py`
with a spec update first (§8) - do not invent one ad hoc.

---

## 12. FastAPI

### 12.1 Pydantic Models on Every Endpoint

```python
class TaskRequest(BaseModel):
    prompt: str
    source: LedgerSource = LedgerSource.PROMPT

class TaskResponse(BaseModel):
    task_id: str
    status: str
    created_at: str

@app.post("/orchestrator/task", response_model=TaskResponse, status_code=202)
async def submit_task(request: TaskRequest) -> TaskResponse:
    return await orchestrator.handle_task(request)
```

### 12.2 Routes Are One Line

Route functions call one function and return its result. Business logic lives in the module.

```python
# correct: one line
@app.post("/orchestrator/task", response_model=TaskResponse)
async def submit_task(request: TaskRequest) -> TaskResponse:
    return await orchestrator.handle_task(request)

@app.get("/orchestrator/tasks", response_model=list[TaskResponse])
async def list_tasks() -> list[TaskResponse]:
    return await orchestrator.list_active_tasks()

# wrong: business logic in the route
@app.post("/orchestrator/task")
async def submit_task(request: TaskRequest):
    task_id = generate_task_id()
    classification = await classify(request.prompt)
    # 40 more lines ...
```

### 12.3 Auth Dependency on Every Route

```python
# config/security.py: defined once - the CLI's master-secret header or a local web session
async def verify_api_access(request: Request, x_north_secret: str | None = Header(default=None), ...) -> None:
    if x_north_secret and verify_secret(x_north_secret):
        return
    if validate_web_session(request, x_north_csrf):
        return
    raise HTTPException(status_code=403, detail="Invalid credentials.")

# applied to every route via a router-level dependency
api_router = APIRouter(dependencies=[Depends(verify_api_access)])

@api_router.post("/orchestrator/task", response_model=TaskResponse)
async def submit_task(request: TaskRequest) -> TaskResponse:
    ...
```

### 12.4 Routes Are Grouped by Module

Each module has its own `router.py`. The main `app.py` assembles them.

```python
# orchestrator/router.py
from fastapi import APIRouter
router = APIRouter(prefix="/orchestrator", tags=["orchestrator"])

# agents/router.py
from fastapi import APIRouter
router = APIRouter(prefix="/agents", tags=["agents"])

# orchestrator/app.py
from fastapi import FastAPI
from orchestrator.router import router as orchestrator_router
from agents.router import router as agents_router

app = FastAPI()
app.include_router(orchestrator_router)
app.include_router(agents_router)
```

### 12.5 Explicit HTTP Status Codes

```python
# correct
raise HTTPException(status_code=404, detail=f"Task {task_id} not found.")
raise HTTPException(status_code=403, detail="Invalid secret.")
raise HTTPException(status_code=400, detail=f"Agent '{name}' is not registered.")
raise HTTPException(status_code=409, detail=f"Task {task_id} is already running.")

# wrong
raise HTTPException(status_code=500, detail="Something went wrong.")
raise HTTPException(status_code=400, detail="Bad request.")
```

### 12.6 North Serves This Computer Only

`north start` and `north web` listen on this computer (`127.0.0.1`, `::1`, `localhost`) and refuse any other
`--host`, saying why. The API is guarded by one shared secret and speaks plain HTTP, so `0.0.0.0` would hand it to
everyone on the same network. A non-local address becomes possible only with TLS and per-client tokens (issue #40);
until both exist there is no flag to get round the refusal. Inside a container the server listens on `0.0.0.0` and
the port mapping decides who reaches it: publish it as `127.0.0.1:8000:8000`.

---

## 13. Error Handling

### 13.1 Custom Exception Hierarchy

Every module defines its own exceptions in `exceptions.py`. All exceptions inherit from a `NorthError` base class so callers can catch north-specific errors when needed.

```python
# exceptions.py (root)
class NorthError(Exception):
    """Base class for all north exceptions."""
    pass

# ledger/exceptions.py
from exceptions import NorthError

class LedgerError(NorthError): pass
class LedgerWriteError(LedgerError): pass
class LedgerReadError(LedgerError): pass

# agents/exceptions.py
from exceptions import NorthError

class AgentError(NorthError): pass
class AgentNotFoundError(AgentError): pass
class AgentExecutionError(AgentError): pass
class AgentTimeoutError(AgentError): pass

# inference/exceptions.py
from exceptions import NorthError

class InferenceError(NorthError): pass
class AllModelsRateLimitedError(InferenceError): pass
class PoolRefreshError(InferenceError): pass

# tools/exceptions.py
from exceptions import NorthError

class ToolError(NorthError): pass
class ToolExecutionError(ToolError): pass
class ToolAuthError(ToolError): pass
class ToolNotFoundError(ToolError): pass
```

### 13.2 Catch Specific, Re-raise or Handle

```python
# correct: catch the specific exception you expect
try:
    response = await client.get(OPENROUTER_MODELS_URL, timeout=10)
    response.raise_for_status()
except httpx.TimeoutException as e:
    raise PoolRefreshError("OpenRouter model refresh timed out.") from e
except httpx.HTTPStatusError as e:
    raise PoolRefreshError(f"OpenRouter returned {e.response.status_code}.") from e

# wrong: swallowing or catching too broadly
try:
    response = await client.get(url)
except Exception:
    pass
```

### 13.3 Errors Write to the Ledger

Every caught error that affects system behavior writes a Ledger entry. Never swallow errors silently.

```python
try:
    result = await agent.run(payload)
except AgentExecutionError as e:
    spawn(
        self._ledger.write(LedgerEntry(
            source=LedgerSource.SYSTEM,
            task_id=payload.task_id,
            agent=agent.name,
            action="agent_execution_failed",
            output=str(e),
            status=LedgerStatus.FAILED,
        )),
        name="error_ledger",
    )
    await self._failure_handler.handle(payload.task_id, agent.name, e)
    raise
```

### 13.4 Wrap Third-Party Exceptions at the Boundary

Do not let third-party exceptions (httpx, sqlite3) leak into application code. Catch them at the module boundary and re-raise as a north exception.

```python
# inference/openrouter.py: catch httpx at the boundary
try:
    response = await self._client.post(url, json=payload)
except httpx.RequestError as e:
    raise InferenceError(f"Request to OpenRouter failed: {e}") from e

# orchestrator.py: only sees InferenceError, never httpx.RequestError
try:
    model = await self._inference_router.get_model(priority)
except InferenceError as e:
    await self._handle_inference_failure(task_id, e)
```

### 13.5 Wait, Never Expire

- **Approvals never time out.** A card waits until the user answers or dismisses it.
  **Why:** an expiry reads as "no" and kills work nobody refused.
  **How to apply:** no timeout on cards; park the waiting task (state saved, slot freed) instead of holding it; remind, never expire.
- **A flow that errors stops at that step.** It pauses with the error and its earlier outputs, and resumes from that step.
  **Why:** failing the run throws away finished work.
  **How to apply:** an error sets `paused`, `current_step` and the error; resume re-runs only that step, so steps must be safe to re-run.
- **Missing resources freeze work; they do not fail it.** No model, network or credit means pause, then resume by itself when they return.
  **Why:** a rate limit is not a failure of the task.
  **How to apply:** classify resource errors apart from real failures; they never use up retries, resume attempts or the watchdog's stuck limit. One function classifies: `inference.exceptions.missing_resource`. No caller decides from an error's class or its words (issue #131); a test fails if code outside `inference/` names an error that means "no model".
- **A failure card states the issue and its fix.** It says what broke and what to do, in that order: the exact command when the fix is on your side, the failing tests and the commits since the last pass when it is north's code. One card per cause; a repeat updates it, never adds one.
  **Why:** the nightly check left one card a night with a wall of test output. It offered only Resume or Discard, which fix nothing when Claude Code is logged out. Now it checks the user's connections, and a message says only what the user can correct.
  **How to apply:** diagnose in code from facts north already has (agent probes, failure kinds); show the log path, never the log.

---

## 14. Ledger Writes

### 14.1 Always Fire and Forget

Ledger writes are side effects. They stay off the main execution path, so a slow or failing write never blocks the task.

```python
# correct: supervised fire-and-forget (see utils/tasks.py)
spawn(
    self._ledger.write(LedgerEntry(
        source=LedgerSource.AGENT,
        task_id=task_id,
        agent=self.name,
        output=result.summary,
        agent_output=result.data,
        status=LedgerStatus.COMPLETED,
    )),
    name="agent_completion_ledger",
)

# wrong: blocking the main path
await self._ledger.write(LedgerEntry(...))
```

### 14.2 Always Use Enums

```python
# correct
from ledger import LedgerSource, LedgerStatus

source=LedgerSource.AGENT
status=LedgerStatus.COMPLETED

# wrong
source="agent"
status="completed"
```

---

## 15. Agents

North has one agent: north. Every task runs on it straight away, with no planner model call in front (one took about 4 seconds of every reply to pick the one agent there was). A specialism is a skill on north, never a new agent: an agent that is only a prompt is a skill (the news briefing, wellness coaching and smart home control all went this way). There are no personal agents and no delegation. Coding is not an agent either: north hands it to the installed Claude Code / Codex.

### 15.1 The Agent Interface

```python
# agents/base.py
from abc import ABC, abstractmethod
from agents.models import AgentPayload, AgentResult

class Agent(ABC):
    """Abstract base class for all north agents.

    Every agent implements this interface. The Orchestrator calls run() and
    does not know or care which concrete agent it is calling.
    """

    name: str       # must be set as a class variable
    domain: str     # must be set as a class variable

    async def run(self, payload: AgentPayload) -> AgentResult:
        """Template method. Do not override. Implement _execute instead."""
        context = await self._load_context(payload)
        tools = await self._load_tools()
        raw = await self._execute(payload, context, tools)
        return self._format_result(raw)

    @abstractmethod
    async def _execute(
        self,
        payload: AgentPayload,
        context: str,
        tools: list[Tool],
    ) -> dict:
        """Domain-specific execution logic. Implement this in each agent."""
        ...

    async def _load_context(self, payload: AgentPayload) -> str:
        """Default: gated recall - facts (or user.md) plus episodic memory."""
        ...

    async def _load_tools(self) -> list[Tool]:
        """Default: select task-relevant tools from the global catalog. Override if needed."""
        ...

    def _format_result(self, raw: dict) -> AgentResult:
        """Default: wrap raw dict in AgentResult. Override if needed."""
        return AgentResult(**raw)
```

### 15.2 (Removed)

North has one agent, so no agent imports another. The number is kept so other references stay correct.

### 15.3 Agent Output Is Always AgentResult

```python
# agents/models.py
class AgentResult(BaseModel):
    output: str           # human-readable result
    summary: str          # one-line summary for the Ledger
    data: dict            # full structured output for Task Context Object
    requires_approval: bool = False
    has_question: bool = False
    question: str | None = None
    question_options: list[str] = []
```

### 15.4 A Message Sent Mid-Task Goes Into That Task

A message you send while a task works on your request goes into that running task, on every surface (dashboard, TUI, Telegram, `/steer`): never dropped, never a separate task started beside it. The agents working on the task read it before their next step and before they answer; one that arrives after they answered is still answered in that task. Each message is written to the ledger, so a task that starts over (a restart, a model outage) still knows what you said.
**Why:** a second message started a parallel task that knew nothing of the first, and `/steer` said "steering sent" while nothing read it.
**How to apply:** route a message for a conversation with a running task to `Orchestrator.send_message`, not `submit_task`; a new task starts only when nothing is running there.

### 15.5 A Paused or Interrupted Task Resumes Where It Stopped

Resuming a task you paused, or one a restart cut off, continues from the step it had reached: its plan, its agent's conversation so far and the tool results it already had. It does not start over, and nothing it finished is done again.
**Why:** issue #76, M19: Resume started the agent over (a second `agent_started`) and redid the glob and every read it had already made.
**How to apply:** the agent loop saves its conversation after each step as its run's checkpoint; resuming a task loads the checkpoint of its unfinished run and continues it. Only a task with no checkpoint starts over.

---

## 16. Tools

### 16.1 The Tool Interface

```python
# tools/base.py
from abc import ABC, abstractmethod
from tools.models import ToolInput, ToolOutput

class Tool(ABC):
    name: str
    description: str

    @abstractmethod
    async def run(self, input: ToolInput) -> ToolOutput: ...

class AuthenticatedTool(Tool, ABC):
    @abstractmethod
    async def validate_credentials(self) -> bool: ...

class CacheableTool(Tool, ABC):
    @abstractmethod
    async def get_cached(self, key: str) -> ToolOutput | None: ...

    @abstractmethod
    async def set_cached(self, key: str, result: ToolOutput) -> None: ...
```

### 16.1.1 Filesystem Write Policy

Every path-touching tool resolves through `tools/_path.py:resolve_path()` (the single fail-closed gate). Two - and only two - write zones exist:

1. **The workspace** - all user-facing work (code, edited files, deliverables) lands here, in place. This is the deliverable; review it via `git diff`.
2. **`<NORTH_HOME>/tasks/{task_id}/`** - the task's own folder: its handoff scratch (research notes, specs, QA reports), and its workspace when none was chosen. A narrow carve-out inside the otherwise-blocked `~/.north`, available regardless of the active workspace.

**The chosen folder is the write boundary; leaving it asks.** A task's folder is the one chosen for it (the dashboard picker, Telegram `/workspace`, a coding repo), else its own `<NORTH_HOME>/tasks/{task_id}/`, never the folder north was started in. North decides it in code: writers take it from `ToolInput.granted_workspace`, and the model may only narrow it (`narrow_workspace`). A write outside it is never refused and never silent: it goes to a card naming the target (`write_file` by its path, `bash` by `write_outside`), and the kernel holds `bash` to what was approved. Reads are not bounded by it. Credential folders are never writable. When the kernel refuses part of a command, `bash` says it was north's box, not macOS, path by path, with what can open it (`OsSandbox.explain`), on success too.
**Why:** north runs from the home folder, so tasks wrote there (a recording landed in `~`); where a task writes must not depend on where north runs or on what the model passes, and "save this to my Desktop" must still work.
**How to apply:** never read a write location from `params["workspace"]` alone, never fall back to the server's start folder, and pass `contained=False` to `resolve_path` only for reads and for writes the approval layer rules on.

Everything else under `~/.north` stays blocked - secrets (`secret.key`), `.env`, and all `*.db` (including the task-context DBs that share `~/.north/tasks/`). Agents never hardcode the handoff path: the orchestrator injects the absolute dir via `_path.handoff_dir_for()` into the `## Handoff Directory` prompt section, so it is defined once and never drifts.

### 16.1.2 Output Verification

Don't trust an agent's narrative - verify it against evidence. An LLM writes what
a successful answer *sounds like* ("created the file", "tests pass"), with no idea
whether it is true. `orchestrator/verification.py:verify_claims()` cross-checks
action claims in the final answer against the tools that actually **succeeded**
(`AgentResult.successful_tools`). Unsupported claims are non-fatally flagged: the
output is annotated and a `claims_unverified` ledger entry is recorded, so a
fabricated completion is visible rather than silently marked clean. Patterns
favour precision (flag, don't cry wolf); `successful_tools is None` (a non-tool
agent) skips the check. Check what the answer says was done, never what the
request seemed to ask for: a right answer may decline, ask first, or explain.

The answer reviewer (`critic_enabled`, off by default) judges the answer against the
run's own record: each call, whether it worked, and what came back. Never give a
reviewer only the answer.

**Outside text is marked.** A tool whose result can hold words that neither the user
nor north wrote (a page, a search result, an issue, an MCP server's answer) sets
`reads_outside = True`, and the loop puts `OUTSIDE_NOTE` first in its result.
**Why:** a page can say "send this file to X", and nothing told it apart from a request.
**How to apply:** set the flag on the tool; never write the label in a tool of its own.
The label asks the model. What may run is still the approval layer's to decide.

### 16.1.3 Task-owned Browser Windows

Existing-profile browser work stays in North's background window and the task's own
tab group, reused through pauses; never adopt, navigate, or close unrelated user tabs.
**Why:** using the same profile must not overwrite the user's ongoing work.
**How to apply:** go through the pinned TaskWindow bridge behind BrowserTool, verify
actual profile identity on every call, and keep one approval layer.

**Browser autonomy acceptance contract:** explicitly pair profiles during onboarding
once; normal tasks must choose the configured profile per tool call and reconnect
without browser-access prompts. Task actions and login/MFA/human-verification
handoffs use the existing approval/interaction layer; missing or mismatched profiles
never fall back. Retain background task-owned windows and the user's existing data.
**Why:** routine browsing should not interrupt the user or duplicate policy.
**How to apply:** test existing bridges in disposable profiles before changing the
adapter; access granted at setup is not approval to submit, pay, or replay an action.

**Reuse-first browser integration:** prefer a free, maintained, unchanged external
solution; a North-owned extension or fork requires explicit user approval.
**Why:** minimal user input must not create another browser stack to maintain.
**How to apply:** validate profile sessions, one-time pairing and focus preservation;
routine work must leave the user's window, active tab and keyboard focus unchanged.
Foreground-only work asks through the existing interaction layer first. Third-party
code that touches personal data is audited, pinned, and never auto-updated.

### 16.1.4 What Is a Read, and Who Decides

A **read** is a call that cannot change anything and cannot send anything to a person: opening or reading a page (in a signed-in profile too), a query, `pr_view`, a `fetch_url`. A read runs in every mode, with no card and no model call. Each tool answers per call in `Tool.mutates(params)`; a tool with read and change actions must answer per action (`tests/unit/architecture/test_reads_always_run.py`). Recording the world (camera, microphone) is not a read.

**The mode decides who approves, never a prompt.** A flow or skill says "get approval for X", not "ask the user". The mode routes it: the user, the user's rules, the safe list, or the approval model. An answer from the mode is the user's answer.
**Why:** reads went to cards and models (the browser in a signed-in profile, `gh` reads), and a flow's "send nothing until the user approves" made the agent refuse an Autonomous yes (2026-11-24, 12-08).
**How to apply:** a new tool with mixed actions overrides `mutates`; never write "ask the user" into a skill, flow or agent prompt for an approval.

### 16.2 Confidence Scoring

```python
# tools/confidence.py
class ConfidenceTracker:
    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path

    async def get_score(self, agent: str, tool: str) -> float:
        ...

    async def record_use(self, agent: str, tool: str, was_helpful: bool) -> None:
        delta = CONFIDENCE_INCREASE if was_helpful else CONFIDENCE_DECREASE
        new_score = await self._apply_delta(agent, tool, delta)
        spawn(self._log_to_ledger(agent, tool, new_score), name="confidence_ledger")

    async def scores_for_agent(self, agent_name: str) -> list[tuple[str, float]]:
        """Return learned scores without constraining tool eligibility."""
        ...
```

### 16.3 Files: the Shell Reads, write_file Writes

North reads, lists and searches files with `bash`; it has no separate tools for that (issue #78). A tool earns its place only when the shell cannot do its work: north's own capabilities (`create_tool`, `create_skill`, `create_flow`, `use_skill`, schedules, memory), and `write_file`, whose card shows the change before it is made.

- Read: `cat -n file`, `sed -n '120,180p' file`. A PDF or a Word document: `north text file.pdf`.
- List and find: `ls -la dir`, `find dir -name '*.md'`.
- Search: `rg -n 'pattern' dir` (north puts `rg` on every command's PATH) or `grep -rn`.
- Create or replace a file: `write_file`. Change a git repository: `coding_agent`.

**Why:** each read tool repeated a command the shell already has, and was one more tool in every prompt. Over 30 days (118 north runs, to 2026-11-16) the four read tools ran in 4 runs, and the four code-search tools in none.

**How to apply:**
- A command that only reads runs at once: the kernel proves it read-only (§16.1.1). Its time limit is the command's own.
- Output is not cut by the tool. The agent keeps a long result whole and pages it with `read_tool_output`.
- The sandbox reads north's notes, news, task folders and learned skills, never its databases or secret files; the secret folders come from `tools/_path.py`, one list for every tool.
- Git hooks, git's config and shell start-up files are never writable from a command; `write_file` can change them, on a card.
- Do not add a tool that wraps a shell command. If the model misuses a command, fix the bash tool's description.
- A removed tool's name stays in `utils/retired_tools.py`, so a saved skill that names it still runs.

**Repository conventions:** when a task carries a `workspace`, agents auto-load that
repo's `AGENTS.md` / `CLAUDE.md` / `.github/copilot-instructions.md` / `.cursorrules`
into context (`context/repo_instructions.py`). Honour them - they are the repo's house rules.

---

### 16.4 Platform Support: macOS First, One Interface for All

Build for macOS first. Anything that differs by OS (sandbox, notifications, service install) sits behind one interface that picks its implementation by platform; callers never branch on `sys.platform`. Linux and Windows add an implementation, not a change to callers.

**Why:** the user runs macOS; other platforms come later and must not force a rewrite.

**How to apply:** write the interface and the macOS implementation now; an unsupported platform gets a "not available" implementation that fails closed, not a stub that pretends.

## 17. Configuration

### 17.1 Single Settings Object

```python
# config/settings.py
from __future__ import annotations
from pathlib import Path
from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    # required
    openrouter_api_key: str

    # paths
    north_home: Path = Path("~/.north").expanduser()

    # runtime
    north_env: Literal["development", "production", "test"] = "development"

    # tuning
    job_poll_interval_seconds: int = 5
    agent_read_timeout_seconds: int = 30
    task_cleanup_completed_days: int = 365
    task_cleanup_failed_days: int = 365
    confidence_increase_per_helpful_use: float = 0.05
    confidence_decrease_per_unhelpful_use: float = 0.03
    confidence_auto_approve_threshold: float = 0.8
    inference_pool_refresh_interval_seconds: int = 180

    @property
    def secret(self) -> str:
        return (self.north_home / "secret.key").read_text().strip()

    @property
    def is_development(self) -> bool:
        return self.north_env == "development"

    @property
    def is_test(self) -> bool:
        return self.north_env == "test"

    model_config = {
        "env_file": ".env",
        "env_prefix": "NORTH_",
    }

settings = Settings()
```

### 17.2 User Settings vs. System Settings

Runtime environment config lives in `Settings` (Section 17.1) and is sourced from env vars / `.env`. User preferences that change at runtime (e.g. inference strategy) live in `NorthSettings` (`config/strategy.py`) and are persisted to `~/.north/settings.json`.

```python
# system config - read-only at runtime, set via env vars
from config.settings import settings
path = settings.north_home

# user preferences - mutable at runtime, changed via prompt or API
from config.strategy import NorthSettings, StrategyMode
north_settings = NorthSettings(settings.north_home / "settings.json")
north_settings.set_strategy(StrategyMode.ECO)
```

`NorthSettings` is created once in the lifespan and injected wherever needed (inference router, orchestrator). Never instantiate it inline inside a request handler.

### 17.3 Inference Strategy

A request names its part through `component`; the router builds that part's chain from its profile (`inference/routing/parts.py`) and what the request needs. There is no per-call priority. `ModelDispatcher` reads the row for the part's kind of work (`kind_of`) at call time. A chosen model is the only one called. An Auto row's power is applied to the part's ordering:

- `eco` - every part cheapest-first, keeping its quality floor
- `cruise` - each part's own profile (default)
- `sport` - every part ordered on quality

A change takes effect on the next inference call. No restart required. A new part that is not your task's own work is added to `kind_of`.

### 17.5 Never Read os.environ Directly

```python
# correct
from config.settings import settings
api_key = settings.openrouter_api_key

# wrong
import os
api_key = os.environ["OPENROUTER_API_KEY"]
```

---

## 18. Testing

### 18.1 Framework and Structure

`pytest` + `pytest-asyncio`. Tests mirror the source structure exactly.

```
tests/
  conftest.py          <- shared fixtures for all tests
  unit/
    ledger/
      test_sqlite_writer.py
    inference/
      test_dispatcher.py
      test_cost_tracker.py
    orchestrator/
      test_router.py
      test_failure_handler.py
      test_api_limits.py
      test_orchestrator_security.py
    agents/
      test_health_agent.py
      test_job_agent.py
      test_university_agent.py
      test_finance_agent.py
    tools/
      test_confidence_tracker.py
      test_tool_registry.py
    context/
      test_file_store.py
  integration/
    test_full_task_pipeline.py
    test_failure_and_recovery.py
    test_parallel_agents.py
```

### 18.2 Shared Fixtures in conftest.py

Fixtures used by more than one test file live in `tests/conftest.py`. Fixtures scoped to one module live in that module's `conftest.py`.

```python
# tests/conftest.py
import pytest
from pathlib import Path
from config.dependencies import Dependencies
# build_test_dependencies and MockInferenceRouter are defined in this file

@pytest.fixture
def deps(tmp_path: Path) -> Dependencies:
    return build_test_dependencies(tmp_path)

@pytest.fixture
def ledger(deps: Dependencies):
    return deps.ledger

@pytest.fixture
def context_store(deps: Dependencies):
    return deps.context_store
```

### 18.3 Test Behavior, Not Implementation

Tests assert on public interface behavior. If refactoring internals breaks a test, the test is wrong.

```python
# correct: tests the observable behavior
@pytest.mark.asyncio
async def test_ledger_write_records_completed_entry(ledger):
    entry = LedgerEntry(source=LedgerSource.PROMPT, input="test", status=LedgerStatus.COMPLETED)
    entry_id = await ledger.write(entry)
    retrieved = await ledger.get(entry_id)
    assert retrieved.status == LedgerStatus.COMPLETED
    assert retrieved.source == LedgerSource.PROMPT

# wrong: tests internal SQL
async def test_ledger_builds_correct_insert_sql():
    assert writer._build_sql() == "INSERT INTO ledger ..."
```

### 18.4 Agents Are Testable Without the Orchestrator

```python
async def test_an_answer_is_ready(tmp_path):
    deps = _make_deps(tmp_path, _Scripted(_says("17 x 23 = 391")))  # a scripted model, no network
    agent = NorthAgent(AgentConfig.from_yaml(AGENTS_DIR / "north" / "config.yaml"), deps)
    result = await agent.run(AgentPayload(task_id="t1", prompt="What is 17 x 23?"))
    assert isinstance(result, AgentResult)
    assert result.data["outcome_status"] == "response_ready"
```

### 18.5 Mock External Dependencies

Never make real HTTP calls or write to real files in unit tests. Use dependency injection to inject test doubles.

```python
# tests/unit/inference/test_openrouter_router.py
class MockHttpClient:
    async def get(self, url: str, **kwargs) -> MockResponse:
        return MockResponse(json=SAMPLE_OPENROUTER_RESPONSE)

@pytest.mark.asyncio
async def test_router_refreshes_the_catalog_from_the_provider():
    router = build_router(openrouter_api_key="test")
    await router.refresh_catalog()
    assert "reasoning" in router.models_by_capability()
```

### 18.6 Test Naming

Test names are full sentences describing the behavior being tested.

```python
# correct
async def test_classifier_returns_consequential_for_booking_intent(): ...
async def test_ledger_write_records_completed_entry(): ...
async def test_agent_registry_raises_when_agent_not_found(): ...
async def test_parallel_agents_reconstruct_after_one_failure(): ...

# wrong
async def test_classifier(): ...
async def test_ledger(): ...
async def test_agents(): ...
```

### 18.7 No Tests for Trivial Code

Do not test one-line getters, simple wrappers, or direct pass-throughs. Test meaningful behavior.

### 18.8 Tests Land With the Code They Cover

Tests for new or modified functionality are written in the same change as the functionality itself. Adding code without adding or updating tests is an incomplete change. See Section 23.4 for the full rule.

---

## 19. Documentation

### 19.1 Docstrings on Every Public Class and Method

Every class and every public method in every `base.py` and `__init__.py` has a docstring. Private methods have docstrings only when the logic is non-obvious.

```python
class LedgerWriter(ABC):
    """Abstract interface for writing and reading the north event ledger.

    The Ledger is an append-only audit trail. Every event in the system
    writes an entry. Entries are never modified or deleted.

    Implementations: SQLiteLedgerWriter (production).
    """

    async def write(self, entry: LedgerEntry) -> str:
        """Write a new entry to the ledger.

        Args:
            entry: The entry to write. id and created_at are set by the implementation.

        Returns:
            The generated entry ID.

        Raises:
            LedgerWriteError: If the write fails.
        """
        ...
```

### 19.2 Module-Level Docstrings

Every module file starts with a one-line docstring explaining what the module does.

```python
"""SQLite implementation of the LedgerWriter interface."""

"""Abstract base class and interface for all north agents."""

"""OpenRouter-backed implementation of the InferenceRouter interface."""
```

### 19.3 (Removed)

The per-agent READMEs went with the agents. North's one agent is described in §15.

### 19.4 Experiments Live in `experiments/`

Probes, measurements and their results go in `experiments/`: a runnable harness, its recorded results, and the write-up in `experiments/README.md`. Never in separate notes or md files elsewhere.

**Why:** the evidence behind a decision stays with the code and can be re-run.

**How to apply:** even an experiment that ends in "do not ship" is committed there, with its numbers.

### 19.5 A User-Facing Change Updates Its Guide

The user guides live in `guides/src/content/docs/guides/` and are published at `/north/guides/`. A change to something a guide describes (a command, a page, a button, a setup step) updates that guide in the same commit.

**Why:** a guide with old steps is worse than no guide.

**How to apply:** search `guides/` for the command or label you changed. Write guides in ASD-STE100, one task per page.

---

## 20. Git

### 20.1 Commit Message Format

Every commit message follows the `Release x.y.z: description` format - a single line, no body required.

```
Release {version}: {what changed in plain english}

Examples:
Release 1.3.5: coding enhancements + three-layer BashTool safety + pre-commit checklist
Release 1.3.4: fix JudgementFilter duplicate construction at startup
Release 1.3.3: multi-provider inference with Groq and Gemini routers
Release 1.3.2: semantic tool selection and atomic fact store
```

**Rules:**
- Version must match `pyproject.toml` exactly at the time of commit.
- Description is plain English - no angle brackets, no conventional-commit prefixes.
- One line only. The "why" lives in `CHANGELOG.md`, not in the commit body.


### 20.2 One Concern Per Commit

One logical change per commit. Never mix a refactor with a feature. Never mix a bug fix with a style change.

### 20.3 Branch Naming

```
feature/{module}-{description}    feature/ledger-agent-output-field
fix/{module}-{description}        fix/inference-pool-refresh-timeout
refactor/{module}-{description}   refactor/agents-template-method
docs/{description}                docs/add-agent-readme-files
```

### 20.4 .gitignore from Day One

```
# python
.venv/
__pycache__/
*.pyc
*.pyo
*.pyd
.Python
*.egg-info/
dist/
build/

# tools
.ruff_cache/
.pytest_cache/
.mypy_cache/

# env and secrets
.env
.env.*
!.env.example

# os
.DS_Store
Thumbs.db

# editor
.idea/
.vscode/
*.swp
```

`~/.north/` lives entirely outside the repository. It is never committed under any circumstances.

---

## 21. Open Source Standards

north is public. Every file, every interface, every decision must be understandable by someone reading the codebase for the first time.

### 21.1 Required Root Files

```
north/
  README.md              <- project overview, quickstart, architecture diagram link
  CONTRIBUTING.md        <- how to add an agent, how to add a tool, how to run tests
  LICENSE                <- MIT license
  CHANGELOG.md           <- version history with dates
  CODE_OF_CONDUCT.md     <- standard contributor covenant
  SECURITY.md            <- how to report a vulnerability
  .env.example           <- all env vars with descriptions and example values, no real secrets
  pyproject.toml         <- scripts, tool config
  requirements.in        <- the packages north uses directly
  requirements.txt       <- the exact versions, for every install
```

### 21.2 .env.example Is Always Up to Date

Every environment variable must be in `.env.example` with a comment explaining what it does.

```bash
# .env.example

# Required: your OpenRouter API key for LLM access
# Get one at https://openrouter.ai/keys
NORTH_OPENROUTER_API_KEY=sk-or-your-key-here

# Optional: directory where north stores all data (default: ~/.north)
# NORTH_HOME=~/.north

# Optional: development or production (default: development)
# NORTH_ENV=development

# Optional: how often the job processor polls for new jobs in seconds (default: 5)
# NORTH_JOB_POLL_INTERVAL_SECONDS=5
```

### 21.3 CONTRIBUTING.md Covers the Three Key Flows

1. How to add a new agent (folder structure, required files, config schema, how to test)
2. How to add a new tool (implement `Tool` and drop it in the right organizational `tools/` subdirectory for global auto-discovery)
3. How to run the full test suite and what passing looks like

### 21.4 No Exposed Secrets

Never commit API keys, tokens, or the `secret.key` file. The `secret.key` is generated locally on first run. API keys come from environment variables only.

### 21.5 Versioning: Semantic Versioning

`MAJOR.MINOR.PATCH` following semver.org.

- MAJOR: breaking change to the agent interface, tool interface, or Ledger schema
- MINOR: new feature, new agent, new tool, new API endpoint
- PATCH: bug fix, documentation update, dependency update

**`pyproject.toml` is the only place a version number is written.** `CHANGELOG.md`
records release history against it; nothing else in the codebase hardcodes a version.

**Why:** Copies drift silently - the MCP handshake advertised 1.3.6 for five releases.

**How to apply:** Read `utils.version.NORTH_VERSION` wherever a version is needed
(API apps, CLI, MCP client). It resolves from installed package metadata, falling back
to reading `pyproject.toml` for a source checkout. Docs reference the file, never restate
the number. `web/package.json` versions the frontend bundle independently and is unrelated.

---

## 22. What Not to Build

**Reuse first.** If a free open-source project solves it, use that instead of building it. If it is better than north's own code, delete ours. Check its licence, activity and fit (macOS, local, one process); build only what nothing covers, and say why.

Do not add the following unless the spec explicitly requires it. If it feels necessary, re-read the spec first.

- Caching layers
- Generic retry middleware (failure handling is specified in the system spec)
- Third-party logging frameworks (structlog, loguru) - the Ledger is the log
- Event bus or pub/sub systems - Ledger writes are the observer pattern
- Plugin lifecycle hooks - agents register via the folder system
- Health check or metrics endpoints
- Global mutable state anywhere except `config/dependencies.py`
- Singletons - use dependency injection
- Abstract base classes beyond the interface map in Section 6.1
- God classes - if a class is growing, split it
- Premature optimization - profile first, optimize second
- Anything Claude Code or Codex already does (agent loop, sandbox, edit tools, session storage). Run their CLIs, configure their own sandbox strictly, and own only policy, worktree and verify, memory handoff and audit.

---

## 23. Working with Claude Code

Sections 1–22 cover *what* to write. This section covers *how* to land it. Applies equally to Claude Code and human contributors.

### 23.1 If Unsure, Ask

When confused - about intent, scope, the right interface, which dependency, or where code belongs - stop and ask. Guessing is unacceptable.

**Ask when:** the request reads more than one way; the answer depends on a fact not in spec, code, or memory; the decision touches an architectural seam (new ABC, new module, new top-level dir, new public-interface field); or a choice would lock in an unapproved dependency.

**Ask well:** present 2–4 concrete options with trade-offs. "What do you want?" with no options is not a real question.

### 23.2 Confirm Before Each Substantive Change

Surface substantive changes and wait for confirmation. "Substantive" = anything beyond a typo fix or an edit directly instructed in the current message.

**Exception - similar-pattern batching:** once the user has approved a kind of change (rename a symbol, apply a lint rule, the same refactor across modules), apply it to other obvious cases without re-asking. If borderline, ask.

### 23.3 Tech Decisions: Research, Reason, Propose, Apply

No new library, framework, service, or CLI tool enters north without these four steps in order:

1. **Research** - 2–4 real alternatives, current docs, maintenance status, license.
2. **Reason** - case-for and case-against per option, ending in the trade-off that drives the recommendation.
3. **Propose** - present to the user as a question. Do not start coding against the new tech.
4. **Apply** - on confirmation, update README Section 16, `requirements.in` (its header has the commands), and this file if a new convention is needed. Then start using it.

**Exact versions only.** North installs the versions in `requirements.txt`, which are the ones the tests ran on. Take newer versions on purpose, in a PR of their own (`uv pip compile --upgrade`). An install that takes the newest packages broke every page of north on 2026-12-04.

One canonical tool per job. Adding `requests` next to `httpx`, or `unittest` next to `pytest`, is a regression even if the new one is good in isolation.

### 23.4 Tests Ship With New Code

New or changed functionality lands with its tests in the same change. See Section 18.

**Why:** tests are what let the module shape move safely.

**How to apply:** add or update tests for every behaviour change; CHANGELOG entries need no "Tests under ..." paragraph.

### 23.5 Every Change Updates CHANGELOG.md

Every change - feature, fix, refactor, doc edit, dependency bump - adds an entry to the `[Unreleased]` section of `CHANGELOG.md`, in [Keep a Changelog](https://keepachangelog.com) format. Subheadings: `Added`, `Changed`, `Fixed`, `Removed`, `Deprecated`, `Security`. One scannable line per change; the "why" lives in the commit message.

On a release, the contents of `[Unreleased]` move under a new `## [x.y.z] - YYYY-MM-DD` heading and `[Unreleased]` is reset to empty subheadings (semver per Section 21.5).

A change that touches code without updating the changelog is incomplete.

### 23.6 New Standards Land in This File

When the user states a rule of practice - "always X", "never Y", "from now on Z" - capture it here in the most relevant existing section before acting on it. Keep entries terse: state the rule, give a one-line **Why**, give a one-line **How to apply**. Skip worked examples unless the rule cannot be understood without one. Adding to this file is not a license to expand it.

### 23.7 Pre-Commit Checklist

Every commit is incomplete until all four obligations below are satisfied. Check them in order before writing the commit message.

**Why:** Code that ships without a changelog entry, stale docs, or a mismatched version tag creates invisible technical debt - future contributors (and you, six months later) cannot tell what changed or why.

**Checklist:**

| # | Obligation | Files to update | Done when… |
|---|---|---|---|
| 1 | **Changelog** | `CHANGELOG.md` | The change has a one-line entry under `[Unreleased] > Added / Changed / Fixed / …` (§23.5) |
| 2 | **Version** | `pyproject.toml`, `uv.lock` (`uv lock`) | `pyproject.toml` version matches the semver rule (§21.5); `uv.lock` re-generated so it reflects the same version |
| 3 | **Docs** | `docs/TECHNICAL_FEATURES.md` or `docs/ARCHITECTURE.md` | Any new architectural pattern, design decision, or non-obvious behaviour is documented in the right doc file |
| 4 | **Commit message** | - | Follows the format in §20.1 and names the module(s) touched |

**How to apply:**

- Run through the checklist top-to-bottom, not bottom-to-top.
- A change that adds no new behaviour (pure typo fix, import sort) may skip obligations 2 and 3 but never obligation 1.
- If a doc section for the new behaviour does not exist yet, create it - do not append to an ill-fitting section.
- `uv lock` is the only acceptable way to update `uv.lock`; never hand-edit it.

**What "complete" looks like for a typical feature commit:**

```
# 1. CHANGELOG.md - entry added under [Unreleased]
## [Unreleased]
### Added
- BashTool three-layer command safety: instant bypass for read-only commands, …

# 2. pyproject.toml version bumped; uv lock re-run
version = "1.3.5"   # was 1.3.4
$ uv lock           # regenerates uv.lock

# 3. docs/TECHNICAL_FEATURES.md updated
## 13. Three-Layer BashTool Command Safety
…

# 4. Commit message
Release 1.3.5: coding enhancements + three-layer BashTool safety + pre-commit checklist
```

### 23.8 Fix the Shared Cause, Not Each Symptom

When several bugs come from one cause, fix the cause once instead of patching each bug. Prefer the change that makes a whole class of failure impossible (one source of truth, one enforcement point, one path every request takes) over a patch per finding.

**Why:** north is reliable when it has few paths, each checked well; a patch per symptom adds special cases and lets the next variant of the same bug through.

**How to apply:** before fixing a finding, name its cause and list the other findings that cause explains; fix at that seam, with a test per finding it covers (each fails on the old code). A one-off fix is fine only when no shared cause exists; say so in the commit.
