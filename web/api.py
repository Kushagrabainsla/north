"""REST endpoints used by the local North browser interface."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import logging
import os
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from approval.models import CardType, DecidedBy, MemoryKind
from approval.unattended_rules import KINDS as RULE_KINDS
from bootstrap.onboarding import _discover_files, _load_progress, run_bootstrap_if_needed
from config.approval_mode import ApprovalMode
from config.env_file import remove_env_key, write_env_key
from config.security import (
    WEB_SESSION_COOKIE,
    consume_pairing,
    issue_pairing,
    issue_web_session,
    verify_api_access,
)
from inference.codex_auth import CodexCredentialProvider
from inference.providers.local_models import LocalServerAddressError, server_root
from inference.registry import PROVIDER_DEFINITIONS, AuthKind, ProviderDefinition
from ledger.base import LedgerFilters
from ledger.models import INFERENCE_CALL, LedgerSource
from memory.extraction import learning_status
from orchestrator.api_context import bind_request_services, current_services, merge
from orchestrator.models import Prompt, TaskRequest
from utils.reveal import reveal
from utils.secrets import redact
from utils.time import localnow
from utils.version import NORTH_VERSION
from web.artifacts import (
    allowed_output_roots,
    artifact_media_type,
    artifact_task_id,
    encode_artifact_id,
    is_readable_artifact,
    is_text_media,
    resolve_artifact,
)
from web.browser_keys import BROWSER_KEY_COOKIE, BROWSER_KEY_MAX_AGE_SECONDS, known_browser, remember_browser

from . import extensions as _extensions
from . import mcp_servers as _mcp_servers_panel
from . import secrets_panel as _secrets
from . import updates as _updates
from . import views as _views
from .conversations import ConversationStore, Turn
from .model_calls import ACTION_INPUTS, decisions

# Compatibility exports for callers that historically imported skill routes
# and their request model from web.api.
SkillUpdate = _extensions.SkillUpdate
SkillCreate = _extensions.SkillCreate
FlowCreate = _extensions.FlowCreate
FlowUpdate = _extensions.FlowUpdate
FlowActivation = _extensions.FlowActivation
FlowRunRequest = _extensions.FlowRunRequest
FlowScheduleCreate = _extensions.FlowScheduleCreate
FlowScheduleUpdate = _extensions.FlowScheduleUpdate
ToolCreate = _extensions.ToolCreate
ToolUpdate = _extensions.ToolUpdate
ToolReadingUpdate = _extensions.ToolReadingUpdate
create_skill = _extensions.create_skill
delete_skill = _extensions.delete_skill
get_skill = _extensions.get_skill
list_skills = _extensions.list_skills
update_skill = _extensions.update_skill
create_flow = _extensions.create_flow
delete_flow = _extensions.delete_flow
get_flow = _extensions.get_flow
activate_flow = _extensions.activate_flow
create_flow_schedule = _extensions.create_flow_schedule
delete_flow_schedule = _extensions.delete_flow_schedule
list_flow_runs = _extensions.list_flow_runs
start_flow_run = _extensions.start_flow_run
update_flow_schedule = _extensions.update_flow_schedule
list_flows = _extensions.list_flows
update_flow = _extensions.update_flow
create_tool = _extensions.create_tool
delete_tool = _extensions.delete_tool
get_tool = _extensions.get_tool
list_tools = _extensions.list_tools
update_tool = _extensions.update_tool
correct_tool_reading = _extensions.correct_tool_reading
extensions_router = _extensions.router

if TYPE_CHECKING:
    from inference.auth import AuthStatus

# The shape the server-owned factory must satisfy. ``authorization_callback`` is
# optional because status and logout do not drive a browser flow, only login
# does. Kept as a type alias rather than a runtime Protocol so the web layer has
# no import-time dependency on how the provider is built.
CodexCredentialsFactory = Callable[..., "_CodexCredentialsLike"]


class _CodexCredentialsLike:  # pragma: no cover - documentation-only structural type
    """Structural description of what the web layer needs from a credentials provider."""

    def status(self) -> AuthStatus: ...
    async def login(self, *, open_browser: bool = True) -> AuthStatus: ...
    async def logout(self) -> None: ...


session_router = APIRouter(prefix="/web", tags=["web"], dependencies=[Depends(bind_request_services)])
logger = logging.getLogger(__name__)
router = APIRouter(
    prefix="/web/api",
    tags=["web"],
    # Bound first so routes can reach this app's wiring via current_services().
    dependencies=[Depends(bind_request_services), Depends(verify_api_access)],
)
router.include_router(extensions_router)
router.include_router(_mcp_servers_panel.router)
router.include_router(_secrets.router)
router.include_router(_updates.router)
router.include_router(_views.router)


@dataclass
class ProviderAuthSession:
    """Non-secret state for one dashboard-managed browser login."""

    provider_id: str
    state: str = "starting"
    authorization_url: str = ""
    detail: str = "Preparing browser login…"
    task: asyncio.Task | None = field(default=None, repr=False)


@dataclass
class WebRuntime:
    """Per-app runtime state for the web layer.

    Not injected wiring - these track work this app has in flight, so they are
    mutable and live alongside the wiring on ``app.state`` rather than at module
    scope, where two apps would share one bootstrap task and one set of logins.
    """

    bootstrap_task: asyncio.Task | None = None
    auth_sessions: dict[str, ProviderAuthSession] = field(default_factory=dict)
    browser_tests: dict[str, dict[str, Any]] = field(default_factory=dict)


def configure(
    app: FastAPI,
    *,
    orchestrator,
    ledger,
    agent_registry,
    job_processor,
    cron_store,
    approval_store,
    north_settings,
    agent_run_store,
    north_home: Path,
    notice_store=None,
    memory=None,
    inference_router=None,
    skill_registry=None,
    flow_registry=None,
    flow_store=None,
    flow_runner=None,
    tool_registry=None,
    mcp_manager=None,
    approval_memory=None,
    readiness=None,
    unattended_rules=None,
    card_continuations=None,
    codex_credentials_factory: CodexCredentialsFactory | None = None,
    telegram_bot_name=None,
) -> None:
    """Contribute the web layer's wiring to *app*.

    Merges rather than replaces: the orchestrator router configures the same app
    and each owns a different slice (CODING_STYLE §22 - no module-level state).

    *codex_credentials_factory* builds the OAuth credential provider the browser
    login/logout/status endpoints use. The server owns it so the HTTP layer never
    constructs it directly; when omitted it falls back to the default provider so
    existing callers keep working.
    """
    merge(
        app,
        orchestrator=orchestrator,
        ledger=ledger,
        agent_registry=agent_registry,
        job_processor=job_processor,
        cron_store=cron_store,
        approval_store=approval_store,
        notice_store=notice_store,
        north_settings=north_settings,
        agent_run_store=agent_run_store,
        north_home=north_home,
        memory=memory,
        approval_memory=approval_memory,
        readiness=readiness,
        unattended_rules=unattended_rules,
        card_continuations=card_continuations,
        inference_router=inference_router,
        skill_registry=skill_registry,
        flow_registry=flow_registry,
        flow_store=flow_store,
        flow_runner=flow_runner,
        tool_registry=tool_registry,
        mcp_manager=mcp_manager,
        conversation_store=ConversationStore(north_home / "web.db"),
        web_runtime=WebRuntime(),
        codex_credentials_factory=codex_credentials_factory or _default_codex_credentials_factory,
        telegram_bot_name=telegram_bot_name,
    )


def _default_codex_credentials_factory(*, authorization_callback: Callable[[str], None] | None = None):
    """Fallback provider factory used when the server does not inject one.

    Indirects through the module-level ``CodexCredentialProvider`` name so tests
    that monkeypatch it keep working, and so callers that never wired a factory
    still get a working provider.
    """
    return CodexCredentialProvider(authorization_callback=authorization_callback)


def _codex_credentials(*, authorization_callback: Callable[[str], None] | None = None):
    """Build a credentials provider from the injected factory for this app.

    Routes go through here rather than constructing ``CodexCredentialProvider``
    so the server owns credential wiring. Falls back to the default factory when
    a test or caller wired the rest of the services without one.
    """
    factory = current_services().codex_credentials_factory or _default_codex_credentials_factory
    return factory(authorization_callback=authorization_callback)


NOT_SIGNED_IN = "This browser is not signed in to north. Open the dashboard with: north web"


class SessionRequest(BaseModel):
    # The one-time token in the address `north web` opens.
    pair: str | None = Field(default=None, max_length=200)


@session_router.post("/session")
async def create_local_session(
    request: Request, response: Response, body: SessionRequest | None = None
) -> dict[str, Any]:
    """A browser session, for a browser signed in here or bringing a pairing token from `north web`."""
    if (request.url.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1", "testserver"}:
        raise HTTPException(status_code=403, detail="The North web interface is local-only.")
    home = current_services().require("north_home")
    if not known_browser(home, request.cookies.get(BROWSER_KEY_COOKIE, "")):
        if body is None or not body.pair or not consume_pairing(body.pair):
            raise HTTPException(status_code=401, detail=NOT_SIGNED_IN)
        response.set_cookie(
            BROWSER_KEY_COOKIE,
            remember_browser(home),
            httponly=True,
            samesite="strict",
            secure=False,
            max_age=BROWSER_KEY_MAX_AGE_SECONDS,
            path="/",
        )
    session = issue_web_session()
    response.set_cookie(
        WEB_SESSION_COOKIE,
        session.token,
        httponly=True,
        samesite="strict",
        secure=False,
        max_age=12 * 60 * 60,
        path="/",
    )
    return {"csrf": session.csrf, "expires_at": session.expires_at}


class PairingOut(BaseModel):
    token: str
    path: str
    expires_at: float


@router.post("/pair", response_model=PairingOut)
async def pair_browser() -> PairingOut:
    """A one-time token that signs one browser in. Asked for with the secret, by `north web`."""
    token, expires_at = issue_pairing()
    return PairingOut(token=token, path=f"/app/?pair={token}", expires_at=expires_at)


class ConversationCreate(BaseModel):
    title: str = Field(default="New chat", max_length=160)
    workspace: str | None = Field(default=None, max_length=4096)
    source: Literal["web", "cli"] = "web"


class ConversationUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=160)
    workspace: str | None = Field(default=None, max_length=4096)
    goal: str | None = Field(default=None, max_length=4000)
    goal_status: Literal["idle", "active", "waiting_for_user", "blocked", "achieved"] | None = None
    pinned: bool | None = None
    archived: bool | None = None


class TurnCreate(BaseModel):
    prompt: Prompt


def _conversation_payload(conversation) -> dict[str, Any]:
    return asdict(conversation)


def _workspace_path(value: str) -> str:
    """Return a stable absolute directory path suitable for a task workspace."""
    if not value.strip():
        return ""
    try:
        path = Path(value).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=422, detail="Workspace does not exist or cannot be accessed") from exc
    if not path.is_dir():
        raise HTTPException(status_code=422, detail="Workspace must be a directory")
    return str(path)


def _workspace_listing(path: str) -> dict[str, Any]:
    """List visible child directories for the local workspace picker."""
    current = Path(_workspace_path(path))
    try:
        directories = sorted(
            (
                {"name": child.name, "path": str(child.resolve())}
                for child in current.iterdir()
                if child.is_dir() and not child.name.startswith(".")
            ),
            key=lambda item: item["name"].casefold(),
        )
    except OSError as exc:
        raise HTTPException(status_code=403, detail="This directory cannot be opened") from exc
    parent = "" if current == current.parent else str(current.parent)
    return {"path": str(current), "parent": parent, "directories": directories[:500]}


def _entry_payload(entry) -> dict[str, Any]:
    return entry.model_dump(mode="json", exclude={"agent_output"})


def _cache_summary(profiles: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarise provider-reported cache use without treating silence as a miss."""
    turns = len(profiles)
    total_input = sum(max(0, int(profile.get("actual_input_tokens") or 0)) for profile in profiles)
    cached = sum(max(0, int(profile.get("cached_tokens") or 0)) for profile in profiles)
    writes = sum(max(0, int(profile.get("cache_write_tokens") or 0)) for profile in profiles)
    reported = cached > 0 or writes > 0
    warm_turns = sum(1 for profile in profiles if int(profile.get("cached_tokens") or 0) > 0)
    return {
        "telemetry": "reported" if reported else "unreported",
        "turns": turns,
        "warm_turns": warm_turns,
        "cold_turns": turns - warm_turns if reported else 0,
        "unknown_turns": 0 if reported else turns,
        "input_tokens": total_input,
        "cached_tokens": cached,
        "uncached_input_tokens": max(0, total_input - cached),
        "cache_write_tokens": writes,
        "input_cache_ratio": cached / total_input if total_input else 0.0,
    }


def _inference_categories(entries: list[Any]) -> list[dict[str, Any]]:
    """Aggregate task model calls by purpose, not by implementation component."""
    grouped: dict[str, dict[str, Any]] = {}
    for entry in entries:
        source = getattr(entry, "source", "")
        if str(source) != LedgerSource.INFERENCE_ROUTER.value or getattr(entry, "action", None) != INFERENCE_CALL:
            continue
        category = str(getattr(entry, "agent", None) or "background")
        row = grouped.setdefault(
            category,
            {
                "category": category,
                "calls": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "cached_tokens": 0,
                "cost_usd": 0.0,
                "unpriced_calls": 0,
                "components": set(),
                "models": set(),
            },
        )
        row["calls"] += 1
        row["tokens_in"] += int(getattr(entry, "tokens_in", None) or 0)
        row["tokens_out"] += int(getattr(entry, "tokens_out", None) or 0)
        row["cached_tokens"] += int(getattr(entry, "cached_tokens", None) or 0)
        cost = getattr(entry, "cost_usd", None)
        if cost is None:
            row["unpriced_calls"] += 1
        else:
            row["cost_usd"] += float(cost)
        if component := getattr(entry, "output", None):
            row["components"].add(component)
        if model := getattr(entry, "model_used", None):
            row["models"].add(model)

    category_order = (
        "planning",
        "agent",
        "context",
        "review",
        "synthesis",
        "memory",
        "perception",
        "background",
    )
    order = {name: index for index, name in enumerate(category_order)}
    result = []
    for row in grouped.values():
        result.append(
            {
                **row,
                "cost_usd": round(row["cost_usd"], 8),
                "components": sorted(row["components"]),
                "models": sorted(row["models"]),
            }
        )
    return sorted(result, key=lambda row: (order.get(row["category"], len(order)), row["category"]))


_ANSWER_ACTIONS = ("agent_completed", "task_synthesis")
# How a task ended, for a task that ended without an answer: why it failed, stopped or stalled.
_END_ACTIONS = ("task_failed", "task_cancelled", "task_needs_attention", "task_completed_with_failures")


def _task_answer(entries: list[Any]) -> tuple[str, str]:
    """What the task says back, and its outcome, from its ledger entries.

    The newest answer; the one combining several agents' answers is written after theirs.
    With none, how the task ended. Never any other entry: every model call writes its
    purpose as output, so a task with no answer yet showed "general" or
    "approval_decider" as its reply.
    """
    for entry in reversed(entries):
        if entry.action in _ANSWER_ACTIONS and entry.output:
            outcome = "working"
            if isinstance(entry.agent_output, dict) and entry.agent_output.get("outcome_status"):
                outcome = str(entry.agent_output["outcome_status"])
            return entry.output, outcome
    for entry in reversed(entries):
        if entry.action in _END_ACTIONS and entry.output:
            return entry.output, "working"
    return "", "working"


# What a new chat turn is told of the earlier ones (see create_turn): the last _ANSWERED_TURNS with
# north's answers, and up to _CONTEXT_TURNS in all, each with what north did.
_CONTEXT_TURNS = 20
_ANSWERED_TURNS = 5
_OLDER_PROMPT_CHARS = 300
_ACTIONS_SHOWN = 4
_ACTION_CHARS = 120
# The loop's own controls say nothing about what north did in a turn.
_UNSHOWN_TOOLS = frozenset({"update_plan", "use_skill", "find_tools", "ask_user", "request_approval", "request_secret"})


async def _turn_actions(task_id: str | None) -> list[str]:
    """What north did in a turn's task: each tool with what it acted on, a few, secrets hidden."""
    store = current_services().agent_run_store
    if store is None or not task_id:
        return []
    shown: list[str] = []
    for run in await store.list_for_task(task_id):
        for event in await store.list_events(run.run_id):
            data = event.get("data") or {}
            tool = str(data.get("tool") or "")
            if event.get("event") != "tool_called" or not tool or tool in _UNSHOWN_TOOLS:
                continue
            params = data.get("params") or {}
            target = next((str(params[key]) for key in ACTION_INPUTS if params.get(key)), "")
            line = f"{tool} {redact(target)}".strip()[:_ACTION_CHARS]
            if line not in shown:
                shown.append(line)
            if len(shown) >= _ACTIONS_SHOWN:
                return shown
    return shown


async def _task_detail(task_id: str | None) -> dict[str, Any] | None:
    if not task_id:
        return None
    orchestrator = current_services().require("orchestrator")
    ledger = current_services().require("ledger")
    task, entries, runs = await asyncio.gather(
        orchestrator.get_task(task_id),
        ledger.query(LedgerFilters(task_id=task_id, limit=300, order_asc=True)),
        current_services().require("agent_run_store").list_for_task(task_id),
    )
    run_events = await asyncio.gather(
        *(current_services().require("agent_run_store").list_events(run.run_id) for run in runs)
    )
    prompt_profiles = {
        run.run_id: [event["data"] for event in events if event["event"] == "prompt_profile"]
        for run, events in zip(runs, run_events, strict=True)
    }
    decided = decisions(
        entries,
        {run.run_id: events for run, events in zip(runs, run_events, strict=True)},
        {run.run_id: run.output or "" for run in runs},
    )
    provider_by_model: dict[str, str] = {}
    if current_services().inference_router is not None:
        for pool in current_services().inference_router.models_by_capability().values():
            for model in pool.models:
                provider_by_model[model.id] = model.provider
    output, outcome_status = _task_answer(entries)
    if task and task.status in {"failed", "cancelled", "needs_attention"}:
        outcome_status = "blocked"
    elif task and task.status == "completed" and outcome_status == "working":
        outcome_status = "response_ready"
    return {
        "task": task.model_dump(mode="json") if task else {"task_id": task_id, "status": "unknown"},
        "output": output,
        "outcome_status": outcome_status,
        # A model call of the agent's own turn carries what it decided: the tools it called, or its answer.
        "entries": [
            {**_entry_payload(entry), **({"decided": decided[entry.id]} if entry.id in decided else {})}
            for entry in entries
        ],
        "inference_categories": _inference_categories(entries),
        "runs": [
            {
                **run.__dict__,
                "started_at": run.started_at.isoformat(),
                "completed_at": run.completed_at.isoformat() if run.completed_at else None,
                "models_used": list(run.models_used),
                "providers_used": sorted({provider_by_model.get(model, "unknown") for model in run.models_used}),
                "skills": list(run.skills),
                "prompt_profiles": prompt_profiles[run.run_id],
                "cache_summary": _cache_summary(prompt_profiles[run.run_id]),
            }
            for run in runs
        ],
    }


async def _turn_payload(turn: Turn) -> dict[str, Any]:
    return {**asdict(turn), "detail": await _task_detail(turn.task_id)}


@router.get("/conversations")
async def list_conversations(q: str = "", archived: bool = False, limit: int = 100) -> list[dict[str, Any]]:
    conversations = await current_services().require("conversation_store").list(query=q, archived=archived, limit=limit)
    return [_conversation_payload(conversation) for conversation in conversations]


@router.get("/workspaces")
async def list_workspace_directories(path: str = Query(default="", max_length=4096)) -> dict[str, Any]:
    settings = current_services().north_settings
    start = path or getattr(settings, "north_workspace", "") or str(Path.home())
    return await asyncio.to_thread(_workspace_listing, start)


@router.post("/conversations", status_code=201)
async def create_conversation(body: ConversationCreate) -> dict[str, Any]:
    # No folder chosen means none: each task then works in its own folder. Filling
    # in north's start folder made every chat look as if you had chosen your home.
    requested_workspace = body.workspace or ""
    conversation = (
        await current_services()
        .require("conversation_store")
        .create(
            body.title,
            _workspace_path(requested_workspace),
            body.source,
        )
    )
    return _conversation_payload(conversation)


@router.patch("/conversations/{conversation_id}")
async def update_conversation(conversation_id: str, body: ConversationUpdate) -> dict[str, Any]:
    conversation = (
        await current_services()
        .require("conversation_store")
        .update(
            conversation_id,
            title=body.title,
            workspace=_workspace_path(body.workspace) if body.workspace is not None else None,
            goal=body.goal,
            goal_status=body.goal_status,
            pinned=body.pinned,
            archived=body.archived,
        )
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return _conversation_payload(conversation)


@router.delete("/conversations/{conversation_id}", status_code=204)
async def delete_conversation(conversation_id: str) -> None:
    deleted = await current_services().require("conversation_store").delete(conversation_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Conversation not found")


@router.get("/conversations/{conversation_id}")
async def get_conversation(conversation_id: str) -> dict[str, Any]:
    store = current_services().require("conversation_store")
    conversation = await store.get(conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    turns = await store.turns(conversation_id)
    payloads = await asyncio.gather(*[_turn_payload(turn) for turn in turns])
    if payloads:
        latest = payloads[-1].get("detail") or {}
        outcome = latest.get("outcome_status")
        task_status = (latest.get("task") or {}).get("status")
        derived_status = conversation.goal_status
        if task_status in {"failed", "cancelled", "needs_attention"} or outcome == "blocked":
            derived_status = "blocked"
        elif outcome == "waiting_for_user":
            derived_status = "waiting_for_user"
        elif task_status in {"pending", "running", "queued", "paused"} or (
            outcome == "response_ready" and derived_status not in {"achieved", "idle"}
        ):
            derived_status = "active"
        if derived_status != conversation.goal_status:
            conversation = (
                await store.update(conversation_id, goal_status=derived_status, touch_updated_at=False) or conversation
            )
    return {**_conversation_payload(conversation), "turns": payloads}


@router.post("/conversations/{conversation_id}/turns", status_code=202)
async def create_turn(conversation_id: str, body: TurnCreate) -> dict[str, Any]:
    store = current_services().require("conversation_store")
    try:
        turn = await store.add_turn(conversation_id, body.prompt)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None

    previous = await store.turns(conversation_id)
    conversation = await store.get(conversation_id)
    if conversation is None:  # The conversation could only disappear between the two store calls.
        raise HTTPException(status_code=404, detail="Conversation not found")
    # Sent while the session's latest task works on it: it goes into that task (CODING_STYLE §15.4).
    latest_task = next((item.task_id for item in reversed(previous[:-1]) if item.task_id), None)
    orchestrator = current_services().require("orchestrator")
    if latest_task and await orchestrator.send_message(latest_task, body.prompt):
        await store.attach_task(turn.id, latest_task)
        return {**asdict(turn), "task_id": latest_task, "joined": True}
    # Each turn is a new task that sees only this text. It used to hold the last five turns' words alone:
    # nine turns into a chat about a study guide, north said it had not opened the guide, which it had
    # read in the first turn (issue #82, a small item). Now every turn says what north did, and older
    # turns are kept short, without north's answers.
    earlier = previous[-(_CONTEXT_TURNS + 1) : -1]
    older_parts: list[str] = []
    context_parts: list[str] = []
    for index, item in enumerate(earlier):
        did = await _turn_actions(item.task_id)
        did_line = f"\nNorth used: {'; '.join(did)}" if did else ""
        if index < len(earlier) - _ANSWERED_TURNS:
            older_parts.append(f"User: {redact(item.prompt)[:_OLDER_PROMPT_CHARS]}{did_line}")
            continue
        detail = await _task_detail(item.task_id)
        # A pending/paused turn has no authoritative final answer yet. Injecting
        # its partial output makes the next task look like a continuation of the
        # previous question and can cause North to answer the wrong turn.
        if not detail or detail.get("task", {}).get("status") != "completed":
            continue
        answer = detail.get("output", "")
        if answer:
            context_parts.append(f"User: {item.prompt}\nNorth: {answer[:4000]}{did_line}")
    context_sections: list[str] = []
    if conversation.goal:
        context_sections.append(
            "## Active session goal\n"
            f"Goal: {conversation.goal}\n"
            f"Status before this turn: {conversation.goal_status}\n"
            "A finished response is not proof that this goal is achieved. Continue advancing it, "
            "and report clearly when you are waiting for the user or blocked."
        )
    if older_parts:
        context_sections.append(
            "## Earlier in this chat (older turns, without north's answers)\n" + "\n\n".join(older_parts)
        )
    if context_parts:
        context_sections.append("## Recent conversation\n" + "\n\n".join(context_parts))
    context = "\n\n".join(context_sections)
    task = await orchestrator.submit_task(
        TaskRequest(
            prompt=body.prompt,
            workspace=conversation.workspace,
            context=context,
            idempotency_key=f"conversation:{conversation_id}:{turn.id}",
        )
    )
    await store.attach_task(turn.id, task.task_id)
    return {**asdict(turn), "task_id": task.task_id, "detail": {"task": task.model_dump(mode="json")}}


@router.get("/tasks/{task_id}")
async def web_task_detail(task_id: str) -> dict[str, Any]:
    detail = await _task_detail(task_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return detail


def _notices() -> list[dict[str, Any]]:
    """What north delivered and you have not dismissed: reminders, how scheduled runs ended."""
    store = current_services().notice_store
    return [] if store is None else [notice.as_dict() for notice in store.waiting()]


@router.get("/notices")
async def notices() -> list[dict[str, Any]]:
    return _notices()


@router.post("/notices/{notice_id}/dismiss", status_code=204)
async def dismiss_notice(notice_id: str) -> None:
    if not current_services().require("notice_store").dismiss(notice_id):
        raise HTTPException(status_code=404, detail="No such notice waiting")


@router.get("/approvals")
async def approvals(limit: int = 100) -> list[dict[str, Any]]:
    """Every card, with what deciding it will actually cause and who decided it.

    `next_step` is the part the page cannot work out for itself. Since resolving
    a card runs the step its creator registered, "this submits the application"
    and "this saves a draft" are different consequences behind identical-looking
    buttons - and the review page exists so you can judge before deciding.
    """
    continuations = current_services().card_continuations
    # Old databases may contain completion notices from before notifications
    # were separated from decisions. They must not reappear as actionable work.
    cards = [
        card
        for card in current_services().require("approval_store").all(limit)
        if card.type is not CardType.INFORMATION
    ]
    payload = []
    for card in cards:
        item = card.model_dump(mode="json")
        item["next_step"] = "" if continuations is None else continuations.description_for(card.source)
        _label_decision(item)
        if item["overruled"] is not None:
            _label_decision(item["overruled"])
        payload.append(item)
    return payload


def _label_decision(decision: dict[str, Any]) -> None:
    """Add who decided, and each memory's kind, in words, so every surface says them the same way."""
    try:
        decision["decided_by_label"] = DecidedBy(decision["decided_by"]).label
    except ValueError:
        decision["decided_by_label"] = ""
    for ref in decision["memory_used"]:
        ref["label"] = MemoryKind(ref["kind"]).label


@router.get("/routing/decisions")
async def routing_decisions(
    task_id: str | None = None, part: str | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    """Every endpoint a task's calls tried or skipped, and what each one answered."""
    return current_services().require("inference_router").routing_decisions(task_id=task_id, part=part, limit=limit)


def _bootstrap_overview(home: Path) -> tuple[list, list[str], bool]:
    """Read bootstrap state from disk: (progress, candidate paths, completed?).

    Blocking - `_discover_files()` walks the filesystem, so call via to_thread.
    """
    progress = _load_progress(home) or []
    candidates = [str(path.resolve()) for path in _discover_files()]
    marker = home / ".bootstrapped"
    if marker.exists() and not progress:
        # A finished run keeps no per-file record: a file is read if it is no
        # newer than the run. One saved or changed since is not, and says so.
        finished = marker.stat().st_mtime
        progress = [
            {"path": path, "status": "completed"} for path in candidates if Path(path).stat().st_mtime <= finished
        ]
    return progress, candidates, marker.exists()


@router.get("/system")
async def system_overview() -> dict[str, Any]:
    from orchestrator.api.settings import embeddings_row

    settings = current_services().require("north_settings")
    # The model itself is a row in the Settings Models panel; here it is only the local provider's state.
    embeddings = embeddings_row()
    providers = []
    for definition in PROVIDER_DEFINITIONS:
        credential = definition.resolve_credential(settings)
        configured = definition.is_configured(settings)
        state, state_detail = ("configured" if configured else "not_configured"), ""
        if definition.auth_kind is AuthKind.LOCAL:
            state, state_detail = embeddings.state, embeddings.detail
        elif configured:
            state, state_detail = _provider_state(definition.id)
        providers.append(
            {
                "id": definition.id,
                "name": definition.display_name,
                "description": definition.description,
                "auth_kind": definition.auth_kind.value,
                "configured": configured,
                # What trying it found, where north has tried: "configured" says only that a key is saved.
                "state": state,
                "state_detail": state_detail,
                "env_key": definition.env_key,
                "setup_url": definition.setup_url,
                "credential_hint": _credential_hint(definition, credential),
            }
        )
    home = current_services().require("north_home")
    # _discover_files() walks the user's home directory - off-thread so this
    # GET never stalls the event loop (CODING_STYLE §10.3).
    progress, candidates, bootstrapped = await asyncio.to_thread(_bootstrap_overview, home)
    completed = progress
    read = {item["path"] for item in completed if item.get("status") == "completed"}
    return {
        "providers": providers,
        # Models, power, embeddings, MCP servers and the browser engine are on the Settings page only (#80):
        # a second copy here repeated it or disagreed with it.
        "settings": {"autonomy": settings.autonomy.value},
        "bootstrap": {
            "status": "complete" if bootstrapped else ("in_progress" if progress else "not_started"),
            "completed": completed,
            "candidates": candidates,
            "candidate_count": len(candidates),
            "unread": [path for path in candidates if path not in read],
        },
    }


@router.get("/bootstrap")
async def bootstrap_status() -> dict[str, Any]:
    return (await system_overview())["bootstrap"]


@router.get("/memory/facts")
async def memory_facts() -> list[dict[str, Any]]:
    """Return durable facts for the Memory view without exposing embeddings."""
    memory = current_services().memory
    return [] if memory is None else await memory.list_facts()


@router.get("/memory/learning")
async def memory_learning() -> dict[str, Any]:
    """How far north has read your messages to learn from them, so a stall is visible."""
    services = current_services()
    return await learning_status(services.require("ledger"), services.require("north_home"))


@router.get("/memory/episodes")
async def memory_episodes(limit: int = 50) -> list[dict[str, Any]]:
    """What north remembers of past tasks, newest first.

    Consolidated after a task ends and used to recognise a situation it has been
    in before. Read-only here: an episode is a record of what happened, so the
    honest way to change one is to do the thing differently, not to edit the note.
    """
    memory = current_services().memory
    return [] if memory is None else await memory.recent_notes(limit=limit)


@router.get("/memory/approvals")
async def memory_approvals() -> list[dict[str, Any]]:
    """The decisions autonomous mode replays instead of asking.

    The whole point of showing them: a rule you cannot see is one you cannot check
    before trusting it with more autonomy.
    """
    memory = current_services().approval_memory
    return [] if memory is None else memory.all_decisions()


@router.delete("/memory/approvals/{fingerprint}", status_code=204)
async def forget_memory_approval(fingerprint: str) -> None:
    """Withdraw one learned decision, so north asks about that action again."""
    memory = current_services().require("approval_memory")
    if not memory.forget(fingerprint):
        raise HTTPException(status_code=404, detail="No learned decision with that fingerprint")


@router.get("/memory/rules")
async def memory_rules() -> list[dict[str, Any]]:
    """The rules your answers made: what north may do without asking, up to which limit, and what it never does."""
    memory = current_services().approval_memory
    return [] if memory is None else await asyncio.to_thread(memory.rules.all)


@router.delete("/memory/rules/{rule_id}", status_code=204)
async def remove_memory_rule(rule_id: int) -> None:
    """Withdraw one rule, so north asks about that kind of action again."""
    memory = current_services().require("approval_memory")
    if not await asyncio.to_thread(memory.rules.remove, rule_id):
        raise HTTPException(status_code=404, detail="No rule with that id")


@router.get("/readiness")
async def readiness_status() -> dict[str, Any] | None:
    """How well north's guesses matched your answers, for each area of work. None when nothing keeps them."""
    readiness = current_services().readiness
    return None if readiness is None else await asyncio.to_thread(readiness.status)


@router.post("/readiness/check", status_code=202)
async def readiness_check() -> dict[str, Any]:
    """Start a check: north guesses at past decisions, then writes a few practice questions."""
    readiness = current_services().require("readiness")
    readiness.check()
    return await asyncio.to_thread(readiness.status)


class PracticeAnswer(BaseModel):
    yes: bool
    reason: str = Field(default="", max_length=500)


@router.post("/readiness/questions/{question_id}")
async def answer_practice_question(question_id: int, body: PracticeAnswer) -> dict[str, Any]:
    """Answer one practice question, and see what north had guessed."""
    readiness = current_services().require("readiness")
    answered = await asyncio.to_thread(readiness.answer, question_id, body.yes, body.reason)
    if answered is None:
        raise HTTPException(status_code=404, detail="No practice question with that id waits for an answer")
    return answered


@router.delete("/readiness/questions/{question_id}", status_code=204)
async def take_back_practice_answer(question_id: int) -> None:
    """Take back your answer to one practice question, so north no longer reads it."""
    readiness = current_services().require("readiness")
    if not await asyncio.to_thread(readiness.take_back, question_id):
        raise HTTPException(status_code=404, detail="No answer to a practice question with that id")


class UnattendedRuleCreate(BaseModel):
    kind: str = Field(max_length=40)
    pattern: str = Field(min_length=1, max_length=200)
    note: str = Field(default="", max_length=500)


class UnattendedRuleUpdate(BaseModel):
    enabled: bool | None = None
    note: str | None = Field(default=None, max_length=500)


@router.get("/unattended/rules")
async def unattended_rules() -> dict[str, Any]:
    """The safe-action list: what north runs in `safe` and `autonomous` mode without asking.

    Returned with the live approval mode, because a rule fires only in `safe`
    and `autonomous` (which checks the list before its model): in `ask` the
    table is inert, and in `yolo` everything is allowed before it is read.
    Showing rules that cannot fire, with no indication of that, is how someone
    concludes the feature is broken.
    """
    store = current_services().unattended_rules
    north_settings = current_services().north_settings
    mode = north_settings.autonomy if north_settings else ApprovalMode.ASK
    return {
        "mode": mode.value,
        "active": mode in {ApprovalMode.SAFE, ApprovalMode.AUTONOMOUS},
        "kinds": list(RULE_KINDS),
        "rules": [] if store is None else [rule.as_dict() for rule in store.all()],
    }


@router.post("/unattended/rules", status_code=201)
async def add_unattended_rule(body: UnattendedRuleCreate) -> dict[str, Any]:
    """Add a rule of your own to the safe-action list."""
    store = current_services().require("unattended_rules")
    try:
        return store.add(body.kind, body.pattern, body.note).as_dict()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.patch("/unattended/rules/{rule_id:path}")
async def update_unattended_rule(rule_id: str, body: UnattendedRuleUpdate) -> dict[str, Any]:
    """Enable, disable or annotate one rule."""
    store = current_services().require("unattended_rules")
    updated = store.update(rule_id, enabled=body.enabled, note=body.note)
    if updated is None:
        raise HTTPException(status_code=404, detail="No rule with that id")
    return updated.as_dict()


@router.delete("/unattended/rules/{rule_id:path}", status_code=204)
async def delete_unattended_rule(rule_id: str) -> None:
    """Remove a rule. A shipped rule is disabled rather than deleted, so an
    upgrade cannot decide to bring back something you took out."""
    store = current_services().require("unattended_rules")
    if not store.delete(rule_id):
        raise HTTPException(status_code=404, detail="No rule with that id")


@router.post("/unattended/rules/restore")
async def restore_unattended_rules() -> dict[str, int]:
    """Re-enable every shipped rule, re-adding any that were removed."""
    store = current_services().require("unattended_rules")
    return {"restored": store.restore_builtins()}


class FactCreate(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    category: str = Field(default="user", max_length=80)
    # The days the fact is true from and until, in the zone set on the Settings page.
    valid_from: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    valid_until: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


@router.post("/memory/facts", status_code=201)
async def create_memory_fact(body: FactCreate) -> dict[str, Any]:
    memory = current_services().require("memory")
    await memory.add_fact(body.content, body.category, valid_from=body.valid_from, valid_until=body.valid_until)
    match = next(
        (fact for fact in await memory.list_facts(body.category) if fact["content"] == body.content.strip()),
        None,
    )
    if match is None:
        raise HTTPException(status_code=409, detail="Fact already exists or was rejected")
    return match


@router.patch("/memory/facts/{fact_id}")
async def update_memory_fact(fact_id: str, body: FactCreate) -> dict[str, Any]:
    memory = current_services().require("memory")
    # Dates change only when sent; sending null clears one.
    dates = (body.valid_from, body.valid_until) if body.model_fields_set & {"valid_from", "valid_until"} else None
    if not await memory.update_fact(fact_id, body.content, body.category, dates):
        raise HTTPException(status_code=404, detail="Fact not found or rejected")
    return next(fact for fact in await memory.list_facts() if fact["id"] == fact_id)


@router.delete("/memory/facts/{fact_id}", status_code=204)
async def delete_memory_fact(fact_id: str) -> None:
    if not await current_services().require("memory").delete_fact(fact_id):
        raise HTTPException(status_code=404, detail="Fact not found")


class BootstrapRequest(BaseModel):
    paths: list[str] = Field(default_factory=list, max_length=25)


@router.post("/bootstrap", status_code=202)
async def start_bootstrap(body: BootstrapRequest) -> dict[str, Any]:
    runtime = current_services().require("web_runtime")
    memory = current_services().memory
    if memory is None or not memory.keeps_facts or current_services().inference_router is None:
        raise HTTPException(status_code=503, detail="Bootstrap dependencies are not ready")
    if runtime.bootstrap_task and not runtime.bootstrap_task.done():
        return {"status": "in_progress"}
    candidates = {str(path.resolve()) for path in _discover_files()}
    selected = {str(Path(path).expanduser().resolve()) for path in body.paths}
    if selected and not selected.issubset(candidates):
        raise HTTPException(status_code=400, detail="One or more selected files are not eligible bootstrap sources")
    runtime.bootstrap_task = asyncio.create_task(
        run_bootstrap_if_needed(
            memory,
            current_services().inference_router,
            current_services().require("north_home"),
            selected_paths=selected or None,
        )
    )
    return {"status": "started", "selected": len(selected) or len(candidates)}


class ProviderCredentialUpdate(BaseModel):
    api_key: str = Field(min_length=1, max_length=512)


def _provider_definition(provider_id: str) -> ProviderDefinition:
    normalized = provider_id.strip().lower().replace("-", "_")
    definition = next((item for item in PROVIDER_DEFINITIONS if item.id == normalized), None)
    if definition is None:
        raise HTTPException(status_code=404, detail="Unknown provider")
    return definition


# How long a key save waits for the providers to answer before it returns; the old router keeps serving
# until the new one has its catalog, however long that takes.
_PROVIDER_CHECK_SECONDS = 20.0


def _credential_hint(definition: ProviderDefinition, credential: str) -> str:
    """How Settings shows a saved value: a server's address in full, a key only by its ends."""
    if definition.auth_kind is AuthKind.SERVER_URL:
        return credential
    if len(credential) > 8:
        return credential[:4] + "…" + credential[-4:]
    return "configured" if credential else ""


def _provider_state(provider_id: str, router_: Any = None) -> tuple[str, str]:
    """What *router_* (default: the live one) found when it last tried *provider_id*; "configured" if it cannot say."""
    router_ = router_ if router_ is not None else current_services().inference_router
    state, detail = getattr(router_, "provider_state", lambda _name: ("unknown", ""))(provider_id)
    return ("configured", "") if state == "unknown" else (state, detail)


async def _refresh_inference_runtime(app: FastAPI) -> Any:
    """Rebuild the live router after provider credentials change, and swap it in once it has its catalog.

    Swapped in at once, the new router had no models until the next pool refresh: for up to three
    minutes /health said "starting", Settings "No models are reachable", and north status counted 0.
    Takes the app so the rebuilt router replaces the one this app's routes read (`merge`), alongside
    swapping it into the live dependency container.
    """
    from config.runtime import get_runtime
    from config.settings import reload_settings
    from inference.runtime import rebuild_runtime_router

    reload_settings()
    deps = get_runtime()
    if deps is None:
        return None
    new_router = rebuild_runtime_router(deps)

    def swap(_: object = None) -> None:
        deps.inference_router = new_router
        deps.cost_tracker.set_inner(new_router)
        merge(app, inference_router=new_router)

    refreshing = asyncio.ensure_future(new_router.refresh_catalog())
    done, _ = await asyncio.wait({refreshing}, timeout=_PROVIDER_CHECK_SECONDS)
    if refreshing in done:
        swap()
        return new_router  # this request's services still hold the old one
    logger.info("Providers are still answering; the new keys take effect when they have")
    refreshing.add_done_callback(swap)
    return None


def _provider_auth_payload(definition: ProviderDefinition) -> dict[str, Any]:
    credentials = _codex_credentials()
    status = credentials.status()
    session = current_services().require("web_runtime").auth_sessions.get(definition.id)
    state = session.state if session else ("connected" if status.configured else "disconnected")
    detail = session.detail if session else status.detail
    if session and session.state == "connected" and not status.configured:
        state = "disconnected"
        detail = status.detail
    account_hint = (
        f"…{status.account_id[-6:]}" if status.account_id and len(status.account_id) > 6 else status.account_id
    )
    return {
        "provider_id": definition.id,
        "state": state,
        "configured": status.configured,
        "needs_login": status.needs_login,
        "detail": detail,
        "authorization_url": session.authorization_url if session and state in {"starting", "pending"} else "",
        "account_hint": account_hint or "",
        "expires_at": status.expires_at.isoformat() if status.expires_at else None,
    }


@router.post("/providers/{provider_id}/auth")
async def start_provider_auth(provider_id: str, request: Request) -> dict[str, Any]:
    definition = _provider_definition(provider_id)
    if definition.auth_kind is not AuthKind.OAUTH_PKCE or definition.id != "openai_codex":
        raise HTTPException(status_code=400, detail="This provider does not support browser login")

    existing = current_services().require("web_runtime").auth_sessions.get(definition.id)
    if existing and existing.task and not existing.task.done():
        return _provider_auth_payload(definition)

    ready = asyncio.Event()
    session = ProviderAuthSession(provider_id=definition.id)
    current_services().require("web_runtime").auth_sessions[definition.id] = session

    def authorization_ready(url: str) -> None:
        session.authorization_url = url
        session.state = "pending"
        session.detail = "Complete the OpenAI login in the browser window."
        ready.set()

    credentials = _codex_credentials(authorization_callback=authorization_ready)
    # Captured now: the background login outlives this request, so it cannot
    # read the app off a request that has already finished.
    app = request.app

    async def run_login() -> None:
        try:
            status = await credentials.login(open_browser=False)
            session.state = "connected"
            session.detail = status.detail or "Logged in"
            await _refresh_inference_runtime(app)
        except asyncio.CancelledError:
            session.state = "cancelled"
            session.detail = "Login cancelled"
            raise
        except Exception as exc:
            session.state = "error"
            session.detail = str(exc)
        finally:
            ready.set()

    session.task = asyncio.create_task(run_login(), name=f"provider-auth-{definition.id}")
    try:
        await asyncio.wait_for(ready.wait(), timeout=3)
    except TimeoutError:
        session.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await session.task
        session.state = "error"
        session.detail = "Browser login could not be started"
    return _provider_auth_payload(definition)


@router.get("/providers/{provider_id}/auth")
async def provider_auth_status(provider_id: str) -> dict[str, Any]:
    definition = _provider_definition(provider_id)
    if definition.auth_kind is not AuthKind.OAUTH_PKCE or definition.id != "openai_codex":
        raise HTTPException(status_code=400, detail="This provider does not support browser login")
    return _provider_auth_payload(definition)


@router.delete("/providers/{provider_id}/auth")
async def logout_provider(provider_id: str, request: Request) -> dict[str, Any]:
    definition = _provider_definition(provider_id)
    if definition.auth_kind is not AuthKind.OAUTH_PKCE or definition.id != "openai_codex":
        raise HTTPException(status_code=400, detail="This provider does not support browser login")
    session = current_services().require("web_runtime").auth_sessions.pop(definition.id, None)
    if session and session.task and not session.task.done():
        session.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await session.task
    await _codex_credentials().logout()
    await _refresh_inference_runtime(request.app)
    return _provider_auth_payload(definition)


@router.post("/providers/{provider_id}")
async def update_provider(provider_id: str, body: ProviderCredentialUpdate, request: Request) -> dict[str, Any]:
    definition = _provider_definition(provider_id)
    if not definition.env_key:
        raise HTTPException(status_code=400, detail="This provider uses browser authentication; use the CLI login flow")
    value = body.api_key.strip()
    if definition.auth_kind is AuthKind.SERVER_URL:
        try:
            value = server_root(value)
        except LocalServerAddressError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    home = current_services().require("north_home")
    await asyncio.to_thread(write_env_key, home, definition.env_key, value)
    os.environ[definition.env_key] = value
    refreshed = await _refresh_inference_runtime(request.app)
    # What trying the key found: a key Gemini rejected was answered "saved and runtime refreshed", "Ready".
    state, detail = _provider_state(definition.id, refreshed) if refreshed is not None else ("checking", "")
    return {
        "id": definition.id,
        "configured": True,
        "credential_hint": _credential_hint(definition, value),
        "state": state,
        "state_detail": detail,
    }


@router.delete("/providers/{provider_id}")
async def remove_provider(provider_id: str, request: Request) -> dict[str, Any]:
    """Forget a provider's API key: a wrong one could be replaced but not removed, except by editing .env."""
    definition = _provider_definition(provider_id)
    if not definition.env_key:
        raise HTTPException(status_code=400, detail="This provider uses browser authentication; log out instead")
    home = current_services().require("north_home")
    await asyncio.to_thread(remove_env_key, home, definition.env_key)
    os.environ.pop(definition.env_key, None)
    await _refresh_inference_runtime(request.app)
    return {"id": definition.id, "configured": False, "state": "not_configured", "state_detail": ""}


class TelegramUpdate(BaseModel):
    # Blank keeps the saved token, so the allowlist can change without pasting it again.
    bot_token: str = Field(default="", max_length=256)
    allowed_chat_ids: str = Field(default="", max_length=512)


# What @BotFather issues: the bot's numeric id, a colon, then the secret. Checked
# before the token goes into a Telegram URL.
_TELEGRAM_TOKEN = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{30,}$")


def _telegram_payload(bot: str = "") -> dict[str, Any]:
    from config.settings import settings

    token = settings.telegram_bot_token
    return {
        "configured": settings.telegram_ready,
        "token_hint": f"{token[:4]}…{token[-4:]}" if token else "",
        "allowed_chat_ids": settings.telegram_allowed_chat_ids,
        "problem": settings.telegram_allowlist_problem if token else "",
        "bot": bot,
    }


async def _save_telegram(home: Path, values: dict[str, str]) -> None:
    """Write the values to ~/.north/.env and reload, which the running gateway reads."""
    from config.settings import reload_settings

    for key, value in values.items():
        await asyncio.to_thread(write_env_key, home, key, value)
        os.environ[key] = value
    reload_settings()


@router.get("/telegram")
async def telegram_status() -> dict[str, Any]:
    return _telegram_payload()


@router.post("/telegram")
async def update_telegram(body: TelegramUpdate) -> dict[str, Any]:
    """Save the bot and who may use it. The gateway starts on it within seconds, no restart."""
    import httpx

    from config.settings import settings

    bot_username = current_services().require("telegram_bot_name")
    token = body.bot_token.strip() or settings.telegram_bot_token
    if not _TELEGRAM_TOKEN.fullmatch(token):
        raise HTTPException(status_code=400, detail="Paste the bot token @BotFather gave you, like 123456789:AA…")
    ids = ",".join(part.strip() for part in body.allowed_chat_ids.split(",") if part.strip())
    if problem := settings.model_copy(update={"telegram_allowed_chat_ids": ids}).telegram_allowlist_problem:
        raise HTTPException(status_code=400, detail=f"Use numeric Telegram user ids, not @names. {problem}")
    try:
        bot = await bot_username(token)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Telegram did not accept this token: {exc}") from None
    except httpx.HTTPError:
        # The error text carries the token in its URL, so it is not passed on.
        raise HTTPException(status_code=502, detail="Could not reach Telegram. Check your connection.") from None
    await _save_telegram(
        current_services().require("north_home"),
        {"NORTH_TELEGRAM_BOT_TOKEN": token, "NORTH_TELEGRAM_ALLOWED_CHAT_IDS": ids},
    )
    return _telegram_payload(bot)


@router.delete("/telegram")
async def disconnect_telegram() -> dict[str, Any]:
    """Forget the bot token; the gateway stops polling. Who may use it is kept for next time."""
    await _save_telegram(current_services().require("north_home"), {"NORTH_TELEGRAM_BOT_TOKEN": ""})
    return _telegram_payload()


def _allowed_output_roots() -> list[Path]:
    """Every directory the artifact library may read from."""
    return allowed_output_roots(current_services().require("north_home"))


def _is_readable_artifact(path: Path) -> bool:
    """False for north's own state files, which share ~/.north/tasks with handoffs."""
    return is_readable_artifact(path)


def _artifact_task_id(path: Path, home: Path) -> str:
    """The task a handoff artifact belongs to, or "" for a personal output."""
    return artifact_task_id(path, home)


def _artifact_id(path: Path) -> str:
    return encode_artifact_id(path, current_services().require("north_home"))


def _artifact_path(artifact_id: str) -> Path:
    path = resolve_artifact(artifact_id, current_services().require("north_home"))
    if path is None:
        raise HTTPException(status_code=404, detail="Artifact not found")
    return path


def _list_artifacts_sync(limit: int) -> list[dict[str, Any]]:
    paths: list[Path] = []
    for root in _allowed_output_roots():
        if root.exists():
            paths.extend(path for path in root.rglob("*") if _is_readable_artifact(path))
    paths.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    home = current_services().require("north_home")
    result = []
    # Every artifact belongs to the flow, session or task that made it; a file
    # written outside any task is not listed.
    owned = [(path, task) for path in paths if (task := _artifact_task_id(path, home))]
    for path, task in owned[: max(1, min(limit, 500))]:
        stat = path.stat()
        # The kind is the folder it sits in, skipping the task's own folder.
        folder = path.parent.parent if path.parent.name == task else path.parent
        result.append(
            {
                "id": _artifact_id(path),
                "name": path.name,
                "kind": folder.name,
                "task": task,
                "media_type": artifact_media_type(path),
                "size": stat.st_size,
                "updated_at": stat.st_mtime,
            }
        )
    return result


# A task's own request, as a group name: its first line, short enough for a heading.
_OWNER_NAME_CHARS = 90


async def _artifact_owners(task_ids: list[str]) -> dict[str, dict[str, str]]:
    """Who produced each task's files, by name: the flow, the session, or the request itself."""
    services = current_services()
    flows = await asyncio.to_thread(services.flow_store.flow_names_for_tasks, task_ids) if services.flow_store else {}
    store = services.conversation_store
    sessions = await store.titles_for_tasks(task_ids) if store is not None else {}
    ledger = services.ledger

    async def request_of(task_id: str) -> str:
        entries = await ledger.query(LedgerFilters(task_id=task_id, limit=5, order_asc=True))
        text = next((entry.input for entry in entries if entry.action == "task_received" and entry.input), "")
        first = text.strip().splitlines()[0] if text.strip() else ""
        return first if len(first) <= _OWNER_NAME_CHARS else first[: _OWNER_NAME_CHARS - 1] + "…"

    rest = [task_id for task_id in task_ids if task_id not in flows and task_id not in sessions]
    requests = (
        dict(zip(rest, await asyncio.gather(*(request_of(task_id) for task_id in rest)), strict=True)) if ledger else {}
    )
    owners: dict[str, dict[str, str]] = {}
    for task_id in task_ids:
        if task_id in flows:
            owners[task_id] = {"kind": "flow", "name": flows[task_id], "link": f"/flows/{flows[task_id]}"}
        elif task_id in sessions:
            conversation_id, title = sessions[task_id]
            owners[task_id] = {"kind": "session", "name": title or "Session", "link": f"/sessions/{conversation_id}"}
        else:
            owners[task_id] = {"kind": "task", "name": requests.get(task_id) or "Task", "link": f"/tasks/{task_id}"}
    return owners


@router.get("/artifacts")
async def list_artifacts(limit: int = 100) -> list[dict[str, Any]]:
    """Every readable output, each tagged with the flow, session or task that made it."""
    files = await asyncio.to_thread(_list_artifacts_sync, limit)
    owners = await _artifact_owners(sorted({file["task"] for file in files if file["task"]}))
    for file in files:
        file["owner"] = owners.get(file["task"])
    return files


@router.get("/artifacts/{artifact_id}")
async def get_artifact(artifact_id: str) -> dict[str, Any]:
    """An artifact with its text. A recording, a picture or any other file that is not text has none:
    the page shows it from `/file`. Read as text, a 5-second video was shown as a screen of bytes (issue #81)."""
    path = _artifact_path(artifact_id)
    media_type = artifact_media_type(path)
    content = ""
    if is_text_media(media_type):
        if path.stat().st_size > 2_000_000:
            raise HTTPException(status_code=413, detail="Artifact is too large to preview")
        content = await asyncio.to_thread(path.read_text, "utf-8", "replace")
    return {
        "id": artifact_id,
        "name": path.name,
        "kind": path.parent.name,
        "task": _artifact_task_id(path, current_services().require("north_home")),
        "media_type": media_type,
        "content": content,
    }


@router.get("/artifacts/{artifact_id}/file")
async def get_artifact_file(artifact_id: str) -> FileResponse:
    """The artifact itself, with its media type, so the browser plays or shows it, and can seek in a video.

    A document that can run scripts (HTML, XHTML, SVG) is sealed: its scripts run, but in a page with
    no origin, so they cannot reach north's pages, its API or your session. An agent or the web wrote
    it; served plainly from north's own address, it ran with north's rights when you opened it.
    """
    path = _artifact_path(artifact_id)
    media_type = artifact_media_type(path)
    headers = {"Content-Security-Policy": "sandbox allow-scripts"} if media_type in _SCRIPTABLE_TYPES else None
    return FileResponse(path, media_type=media_type, headers=headers)


# Documents a browser runs scripts in when it shows them.
_SCRIPTABLE_TYPES = frozenset({"text/html", "application/xhtml+xml", "image/svg+xml"})


@router.post("/artifacts/{artifact_id}/reveal")
async def reveal_artifact(artifact_id: str) -> dict[str, bool]:
    """Show the artifact in this computer's file manager. North never opens a file (CODING_STYLE §5.1)."""
    path = _artifact_path(artifact_id)
    if not await asyncio.to_thread(reveal, path):
        raise HTTPException(status_code=409, detail="This computer has no file manager north can open.")
    return {"shown": True}


@router.delete("/artifacts/{artifact_id}", status_code=204)
async def delete_artifact(artifact_id: str) -> None:
    """Delete one file north made. The id is checked as for reading: only a file in the artifact library."""
    path = _artifact_path(artifact_id)
    await asyncio.to_thread(path.unlink)


def _background() -> list[dict[str, Any]]:
    """What north did while you were away: the last day's flow runs, each with a link to the file it saved."""
    runner = current_services().flow_runner
    if runner is None:
        return []
    home = current_services().require("north_home")
    since = localnow() - datetime.timedelta(days=1)
    rows = []
    for run in runner.background(since):
        path = Path(run.pop("file")) if run.get("file") else None
        readable = path is not None and _is_readable_artifact(path)
        rows.append(
            {
                **run,
                "file_name": path.name if path is not None else "",
                "file_id": encode_artifact_id(path, home) if readable and path is not None else "",
            }
        )
    return rows


async def _system_facts() -> dict[str, Any]:
    """What the dashboard's System tile says: what you would otherwise go and look up.

    It said only "online" and the approval mode. Now: each configured model provider, ready or
    failing; each model waiting out a limit, until when and why; whether each existing browser
    profile is connected now (asked without starting its bridge); and north's version.
    """
    services = current_services()
    settings = services.require("north_settings")
    providers = []
    for definition in PROVIDER_DEFINITIONS:
        if definition.auth_kind is AuthKind.LOCAL or not definition.is_configured(settings):
            continue
        state, detail = _provider_state(definition.id)
        providers.append({"name": definition.display_name, "state": state, "detail": detail})
    router_ = services.inference_router
    waiting = [
        {"model": f"{record['provider']}:{record['model']}", "until": record["available_at_epoch"],
         "reason": record.get("reason") or record.get("kind") or ""}
        for record in getattr(router_, "rate_limit_status", list)()
    ]  # fmt: skip
    tool = services.tool_registry.get("browser") if services.tool_registry is not None else None
    bridge = getattr(tool, "existing_browser", None)
    browser = [
        {"name": profile.name, "connected": await bridge.connected(profile)}
        for profile in settings.browser_profiles
        if bridge is not None and profile.enabled and profile.context == "existing"
    ]
    return {
        "status": "online",
        "autonomy": settings.autonomy.value,
        "models": providers,
        "waiting": waiting,
        "browser": browser,
        "version": NORTH_VERSION,
    }


@router.get("/dashboard")
async def dashboard() -> dict[str, Any]:
    system, metrics, conversations = await asyncio.gather(
        _system_facts(),
        current_services().require("ledger").get_metrics(days=7),
        current_services().require("conversation_store").list(limit=6),
    )
    return {
        "system": system,
        # No Flows tile: a run that needs you is a card under Attention, and the Flows page lists the rest.
        "attention": [card.model_dump(mode="json") for card in current_services().require("approval_store").pending()],
        "notices": _notices(),
        "conversations": [_conversation_payload(item) for item in conversations],
        "metrics": metrics,
        # No latest events: north's own background calls filled them, and they said nothing (issue #81).
        # What ran in the background in the last day, in place of a tile for one person's briefing flows.
        "background": _background(),
    }
