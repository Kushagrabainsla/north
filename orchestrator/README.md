# orchestrator

The `orchestrator` package is north's server and its task lifecycle.
`app.py` holds the FastAPI app and its lifespan, which wires every part and starts the background loops.
The `Orchestrator` class is the one way work runs. It owns the lifecycle of every run: a chat task, and a flow run that is a task of its own.
For a chat task it runs the goal check when the task acts outside north, then runs the task on north (the one agent) and records how it ended.
The package also keeps tasks alive across restarts, streams live events, and connects external coding agents to north's approval layer.

## Main parts

### Task lifecycle

| File | Key names | What it does |
|---|---|---|
| `orchestrator.py` | `Orchestrator` | Submits, runs, pauses, resumes and cancels tasks. Also `send_message`, `respond_approval`, `overrule_approval` and `drain_queued_tasks_loop`. `run_work` runs any other kind of work (a flow run's steps) under the same lifecycle. `run_agent_step` is the one retry rule. `cannot_go_on` is the one rule for a run that must not run again by itself. There is no planner model. |
| `models.py` | `TaskRequest`, `TaskResponse`, `Prompt` | The task input and output models. |
| `exceptions.py` | `OrchestratorError`, `NorthStarConflictError`, `TaskCapacityError` | Package errors. `TaskCapacityError` becomes HTTP 429 in `app.py`. |
| `constants.py` | `MAX_CONCURRENT_TASKS`, `MAX_RESUME_ATTEMPTS`, `WATCHDOG_POLL_INTERVAL_SECONDS`, ... | Tuning values. |
| `task_intent.py` | `is_consequential`, `is_repository_overview`, `execution_profile` | Reads a task's intent from its words, with no model call. |
| `north_star.py` | `NorthStarChecker` | Checks a task against the user's goals in `north_stars.md`. |
| `failure_handler.py`, `model_scarcity.py` | `FailureHandler`, `classify_error`, `AgentFailure` | Agent retries, cooldowns, and the kind of a final failure. |
| `result_audit.py`, `verification.py` | `ResultAuditor`, `verify_claims`, `evidence_sufficiency_violations` | Compares what an answer claims with the tools that succeeded. Gives the agent one repair pass, then marks what stays unproven. |
| `journal.py` | `TaskJournal` | Writes a task event to the ledger and to the live stream together. `hold` keeps the start row of a quiet run (north's own scheduled upkeep) back, so the run leaves no task rows unless it stops. |
| `stream.py` | `EventStreamManager` | In-process publish/subscribe of task events for the SSE routes, with a replay buffer. |
| `idempotency.py` | `IdempotencyCache`, `idempotency_key` | Joins duplicate submissions (for example a webhook sent twice) into one task. |
| `provider_messages.py` | `ProviderMessages` | Puts a provider's own message (no credit, a rejected key) on the dashboard, and takes it away when the provider works again. |
| `plan_store.py` | `PlanStore`, `PlanStep` | In-memory checklist for each task, used by the `update_plan` tool. |

### Durable state and recovery

| File | Key names | What it does |
|---|---|---|
| `running_tasks.py` | `RunningTaskStore`, `RunningTask` | The tasks in flight in the one run record (`ledger.RunStore`), each with its full request and a heartbeat. A flow run that is a task of its own is one of them. It holds no SQL. |
| `reconcile.py` | `recover_interrupted_tasks` | The one restart rule, for every run left in `RunningTaskStore`. A run that had not acted runs again where it stopped. A run that had acted, is too old, or was resumed too often does not: `Orchestrator.cannot_go_on` stops it. |
| `watchdog.py` | `watch_stuck_tasks` | Stops a run whose heartbeat is too old. A run that waits for your answer is not stuck. |
| `agent_runs.py` | `AgentRunStore`, `AgentRun`, `RunStatus` | One row for each agent run (also delegated runs and retries) and its important events. |

### Server

| File | Key names | What it does |
|---|---|---|
| `app.py` | `app`, `lifespan` | Builds dependencies, tools, skills, flows and the `Orchestrator`. Registers the built-in flow actions, dispatches jobs (`_dispatch_job`), starts the background loops, and mounts the dashboard at `/app`. |
| `background.py` | `BackgroundLoops` | Runs each forever-loop and starts it again after a failure. `/health` shows each loop. |
| `api_context.py` | `ApiServices`, `current_services`, `bind_request_services`, `merge` | The components a request may reach, kept on `app.state` and bound for each request. |
| `api/` | `router`, `health_router`, `webhook_router`, `coding_gate_router`, `coding_ask_router`, `configure` | REST routes, one module for each area: `task`, `approval`, `stream`, `jobs`, `cron`, `ledger`, `runs`, `settings`, `context`, `inference`, `confidence`, `metrics`, `transcription`, `health`, `webhooks`, `coding_gate`, `coding_ask`. `api/deps.py` holds the shared accessors. |
| `idle_update.py` | `IdleUpdate` | Starts a waiting update only when north was idle for the whole window. |
| `connection_check.py` | `ConnectionCheck`, `Connection` | The nightly check: which of your connections does not work, and what you can do. One dashboard message for each problem. |

### Coding-agent integration

These files connect the `coding_agents` package to north. `app.py` wires them in `_register_coding_agent`.

| File | Key names | What it does |
|---|---|---|
| `coding_gate.py` | `ApprovalJudge` | Sends each action a coding agent asks for to `Approvals.decide`. |
| `coding_ask.py`, `coding_fetch.py` | `ApprovalsAsker`, `ApprovalsFetcher` | Turns an agent's question, or a page fetch, into an approval card. |
| `coding_briefing.py` | `MemoryBriefing` | Gives the agent the user's facts, profile and matching skills before it starts. |
| `coding_workspaces.py`, `worktree.py` | `GitWorkspaces`, `GitWorktreeManager`, `Worktree` | A git worktree on a throwaway branch for each edit run, with the installed dependencies copied in. |
| `coding_landing.py` | `LandingDesk` | Offers the run's change to the user and applies it to the real working tree when they agree. |
| `coding_run_recorder.py` | `AgentRunRecorder` | Records a coding run as a child row in `AgentRunStore`. |
| `verify_command.py` | `detect_verify_command` | Finds a fixed, known test command for a project, so north runs the tests itself. |

### One way to run work

`Orchestrator._process` is the lifecycle of every run. A kind of run supplies only its work.
A chat request is one free agent step (`_run_pipeline`). A flow run is its ordered steps (`FlowRunner._steps` in `tools/universal/flow_runner.py`), started through `run_work`. The work says how it stopped (`ledger.RunOutcome`), and the lifecycle does the rest.

| Concern | The one place |
|---|---|
| The record written before work starts | `ledger.RunStore`, through `RunningTaskStore` and `flows.FlowRunStore` |
| Status values | `ledger.TaskStatus` and `status_of` |
| Start and ending rows, stream events | `run_work`, `_finish_task`, `TaskJournal` |
| Wait for a model, the network or room | `_wait_for_resource`, `drain_queued_tasks_loop` |
| Pause, resume, cancel | `pause_task`, `resume_paused_task`, `cancel_task` |
| Retries | `run_agent_step` (`FailureHandler`; never after the run acted) |
| Heartbeat, acted flag, stuck watchdog | `RunningTaskStore`, `watchdog.py` |
| Restart | `reconcile.py` |
| The run ended: cleanup, cards, cost, learning | `_finish_task`, `_release_finished_task` |

Two things differ by kind, and each is one rule.
A chat task that cannot go on by itself ends failed. A flow run keeps its place, pauses and asks you (`cannot_go_on`).
North's own scheduled upkeep is quiet: it leaves no task rows unless it stops.

The goal check, the result audit and the answer to a late message are the chat request's own work. Step order, inputs, the skill contract, step checks and the notice for a scheduled result are the flow's own (`tools/universal/flow_runner.py`).
A flow run that is a step of another task (a test run an agent starts) only keeps its own record. Its task's lifecycle covers it.
`tests/unit/orchestrator/test_one_way_to_run.py` pins each row of this table for both kinds.

## How north uses it

- `north start` (`cli/_server.py`) and the `Dockerfile` start `uvicorn orchestrator.app:app`.
- The CLI (`cli/main.py`, `cli/tui.py`, `cli/_task_stream.py`), and the dashboard (`web/src/`) call the `/orchestrator/...` REST routes.
- `config/dependencies.py` builds `RunningTaskStore`, `AgentRunStore`, `PlanStore` and `EventStreamManager`. `app.py` builds the `Orchestrator` in `_build_orchestrator`.
- `web/api.py`, `web/extensions.py`, `web/views.py`, `web/updates.py`, `web/secrets_panel.py` and `web/mcp_servers.py` use `current_services` from `api_context.py`. `web/api.py` also uses `TaskRequest` and `Prompt`.
- `app.py` uses `jobs` (scheduler and processor) and `flows` (registry and run store). See `jobs/README.md` and `flows/README.md`.
- The public interface in `__init__.py` `__all__` is `AgentRun`, `AgentRunStore`, `EventStreamManager`, `FailureHandler`, `NorthStarChecker`, `NorthStarConflictError`, `Orchestrator`, `OrchestratorError`, `TaskRequest`, `TaskResponse`. Callers outside the package import the submodules directly today.

## Rules

- A route calls one function and returns its result. Put the logic in a module (CODING_STYLE §12.2).
- Put a new route on `router` in `api/deps.py`, so it gets `verify_api_access` (CODING_STYLE §12.3). Only `/health`, the webhooks (their own secret header) and the coding gate and ask routes (a token for one run) are outside it.
- A route reads components through `current_services()` or the `api/deps.py` accessors. Do not add module-level state (CODING_STYLE §6.3, §22).
- Write a task event through `TaskJournal`, so the ledger and the live stream always agree (CODING_STYLE §4.11).
- The coding-agent files describe an action. Only the approval layer decides (CODING_STYLE §7.3, §7.5).
- Send a message for a running task to `Orchestrator.send_message`, not `submit_task` (CODING_STYLE §15.4).
- A task stays in `RunningTaskStore` exactly while it is in flight. A resumed task continues from its checkpoint (CODING_STYLE §15.5).
- A missing model or network queues a run of any kind. It does not fail it. Cards never time out (CODING_STYLE §13.5).
- Do not add a lifecycle beside `Orchestrator._process`. A new kind of run registers how it starts again (`register_kind`) and runs through `run_work`.
- Check an agent's claims against tool evidence before the result is recorded (CODING_STYLE §16.1.2).
- Start each forever-loop in the lifespan through `BackgroundLoops.start` (CODING_STYLE §10.4).
- `MAX_CONCURRENT_TASKS` counts every run. At the limit `submit_task` raises `TaskCapacityError`. A run that has its record (a flow run) waits in the queue for room.

## Data on disk

- `~/.north/runs.db`: every run, in flight or ended (`ledger.RunStore`). An older north kept tasks in flight in `running_tasks.db`; they are copied in once.
- `~/.north/tasks/tasks.db`: agent runs and their events (`AgentRunStore`).
- `~/.cache/north/coding-worktrees/`: worktrees of coding edit runs (`GitWorkspaces`).
