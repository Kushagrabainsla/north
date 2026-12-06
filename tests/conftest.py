"""Shared pytest fixtures for north.

Test-only utilities (MockInferenceRouter, build_test_dependencies) live here,
not in production code.  Fixtures used by more than one test module also live
here; fixtures scoped to a single module live in that module's own conftest.py.

See docs/CODING_STYLE.md Section 18.2.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from approval.policy import ApprovalPolicy
from approval.terminal import TerminalNotifier
from approval.unattended import UnattendedPolicy
from config.approval_mode import ApprovalMode
from inference.base import InferenceRouter
from inference.models import (
    CompletionRequest,
    CompletionResponse,
    EmbedRequest,
    EmbedResponse,
    ModelEntry,
    ModelGroup,
    ToolCallRequest,
    ToolCallResponse,
    TranscriptionRequest,
    TranscriptionResponse,
)
from jobs import SQLiteJobProcessor
from ledger import SQLiteLedgerWriter
from memory import SQLiteContextStore


@pytest.fixture(autouse=True)
def _tools_without_packages_use_this_python(monkeypatch):
    """A tool north wrote that names no packages runs on this Python, which has the MCP SDK the runner needs.

    Making its own environment would ask uv for a fresh one and the network for the SDK, in every test that
    checks a draft. A test about environments themselves (tests/unit/tools/test_learned_env.py) makes real
    ones, and a draft that names packages still gets its own.
    """
    from tools.learned_env import ToolEnvironments

    real = ToolEnvironments.python_for

    async def python_for(self, tool: str, packages: list[str]) -> Path:
        if not packages and not getattr(self, "real_environments", False):
            return Path(sys.executable)
        return await real(self, tool, packages)

    monkeypatch.setattr(ToolEnvironments, "python_for", python_for)


@pytest.fixture(autouse=True)
def _isolated_north_home(tmp_path_factory, monkeypatch):
    """Point NORTH_HOME at a throwaway directory for every test.

    ``tools._path._handoff_root`` reads NORTH_HOME from the environment, so any
    test that did not set it wrote into the developer's real ``~/.north/tasks``.
    Fixture directories (``t1``, ``resumed-task-1``, ``t_pause_race``) were found
    sitting among genuine task artifacts on a live install.

    The lru_caches over the resolved roots are cleared on the way in and out, so
    no test inherits a path that was resolved under a different home.
    """
    from config.settings import settings
    from tools import _path

    home = tmp_path_factory.mktemp("north_home")
    monkeypatch.setenv("NORTH_HOME", str(home))
    # The env var alone is not enough. `settings` is instantiated at import, so
    # it read NORTH_HOME once and never again - anything asking
    # `settings.north_home` was still being pointed at the developer's real
    # ~/.north. The integration test that boots the whole app was reading live
    # approval cards from it, and passed or failed depending on what was sitting
    # in that database.
    monkeypatch.setattr(settings, "north_home", home)
    # Nor is the developer's ~/.north/.env any business of a test. `settings`
    # read it at import, so a test passed locally on the developer's real
    # Telegram allowlist and failed in CI, which has none - for every push
    # from 459b413 on, unnoticed. Every setting starts from its default here,
    # with only the process environment applied, exactly as in CI.
    clean = type(settings)(_env_file=None)
    for name in type(settings).model_fields:
        if name != "north_home":
            monkeypatch.setattr(settings, name, getattr(clean, name))
    _path._handoff_root.cache_clear()
    _path._resolved_blocked_prefixes.cache_clear()
    yield home
    _path._handoff_root.cache_clear()
    _path._resolved_blocked_prefixes.cache_clear()


@pytest.fixture
def chrome_installed(monkeypatch):
    """A Chrome on this machine for the browser tool, which is otherwise not offered and refuses calls."""
    monkeypatch.setattr("tools.universal.browser._find_chrome", lambda: "/usr/bin/google-chrome")


@pytest.fixture
def move_north_home(monkeypatch):
    """Move north's home for one test: NORTH_HOME and `settings.north_home` together.

    Code asks `settings.north_home`; `utils.handoff` reads NORTH_HOME, since it
    may not import config. Setting one of them alone leaves the two disagreeing.
    """
    from config.settings import settings
    from tools import _path

    def move(home: Path) -> Path:
        monkeypatch.setenv("NORTH_HOME", str(home))
        monkeypatch.setattr(settings, "north_home", home)
        _path._handoff_root.cache_clear()
        _path._resolved_blocked_prefixes.cache_clear()
        return home

    return move


class MockInferenceRouter(InferenceRouter):
    """Deterministic stand-in for InferenceRouter in tests.

    Returns fixed canned responses so tests don't make real network calls.
    The default complete() response is ``{"extract": false}`` (valid JSON that
    the extraction pipeline ignores), keeping tests quiet without side effects.
    Override individual methods on a per-test instance when needed.
    """

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        return CompletionResponse(
            text='{"extract": false}',
            model_used="mock-model",
            tokens_in=10,
            tokens_out=5,
            cost_usd=0.0,
        )

    async def transcribe(self, request: TranscriptionRequest) -> TranscriptionResponse:
        return TranscriptionResponse(
            text="mocked transcription",
            model_used="mock-whisper",
            cost_usd=0.0,
        )

    async def refresh_catalog(self) -> None:
        pass

    def models_by_capability(self) -> dict[str, ModelGroup]:
        return {
            "reasoning": ModelGroup(name="reasoning", models=[ModelEntry(id="mock-reasoning", provider="mock")]),
            "fast_cheap": ModelGroup(name="fast_cheap", models=[ModelEntry(id="mock-fast_cheap", provider="mock")]),
            "high_volume": ModelGroup(name="high_volume", models=[ModelEntry(id="mock-high_volume", provider="mock")]),
            "free_fallback": ModelGroup(name="free_fallback", models=[ModelEntry(id="mock-free", provider="mock")]),
        }

    async def complete_with_tools(
        self,
        request: ToolCallRequest,
        token_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> ToolCallResponse:
        text = "Mocked agent response."
        if token_callback is not None:
            await token_callback(text)
        return ToolCallResponse(
            type="message",
            content=text,
            calls=[],
            model_used="mock-model",
        )

    async def embed(self, request: EmbedRequest) -> EmbedResponse:
        return EmbedResponse(
            embeddings=[[0.0] * 8 for _ in request.texts],
            model_used="mock-embed",
        )


def build_test_dependencies(tmp_path: Path):
    """Return a dependency bundle wired to isolated temp paths with mock inference."""
    from dataclasses import dataclass

    from memory.base import ContextStore

    @dataclass
    class TestDependencies:
        context_store: ContextStore
        ledger: SQLiteLedgerWriter
        inference_router: MockInferenceRouter
        notifier: TerminalNotifier
        job_processor: SQLiteJobProcessor

    return TestDependencies(
        context_store=SQLiteContextStore(tmp_path / "memory.db"),
        ledger=SQLiteLedgerWriter(tmp_path / "ledger.db"),
        inference_router=MockInferenceRouter(),
        notifier=TerminalNotifier(),
        job_processor=SQLiteJobProcessor(tmp_path / "jobs.db"),
    )


# ---------------------------------------------------------------------------
# Pytest fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_inference() -> MockInferenceRouter:
    return MockInferenceRouter()


@pytest.fixture
def test_deps(tmp_path: Path):
    """Full dependency bundle with isolated SQLite databases and mock inference."""
    return build_test_dependencies(tmp_path)


class StubDecider:
    """A memory decider with a fixed answer, which remembers what it was asked."""

    def __init__(self, answer=None) -> None:
        self._answer = answer
        self.asked: list = []

    async def rule(self, action, session=None):
        self.asked.append(action)
        return self._answer

    async def answer(self, card, session=None):
        self.asked.append(card)
        return self._answer


def deciding(decision: str, chosen: str = "", reason: str = "fits the user", used: tuple[str, ...] = ()):
    """A `StubDecider` that always decides *decision*; *used* are facts it cites."""
    from approval.models import DecidedBy, MemoryKind, MemoryRef
    from approval.policy import Answer

    refs = tuple(MemoryRef(kind=MemoryKind.FACT, text=text) for text in used)
    return StubDecider(Answer(decision, chosen, reason, DecidedBy.MEMORY_DECIDER, refs))


def approval_policy(
    mode: ApprovalMode | None = None,
    *,
    memory=None,
    decider=None,
):
    """The real ApprovalPolicy, wired for a test.

    One helper so a change to how north decides is made in one place rather
    than echoed into every tool test - which is how the seven copies this
    replaced came to disagree with each other.
    """
    resolved = mode or ApprovalMode.ASK
    return ApprovalPolicy(
        mode_provider=lambda: resolved,
        unattended=UnattendedPolicy(),
        approval_memory=memory,
        decider=decider,
    )


def approvals(
    mode: ApprovalMode | None = None,
    *,
    store=None,
    memory=None,
    decider=None,
    rejections=None,
):
    """The real approval layer, wired for a test - see `bind_approvals`."""
    from approval.approvals import Approvals
    from approval.interaction import UserInteraction
    from approval.store import ApprovalStore

    policy = approval_policy(mode, memory=memory, decider=decider)
    return Approvals(policy, UserInteraction(store or ApprovalStore()), rejections=rejections)


def bind_approvals(tool, mode: ApprovalMode | None = None, **kw):
    """Give *tool* the approval layer, as `ToolRegistry` does, and return it."""
    tool.approvals = approvals(mode, **kw)
    return tool


def approving_store():
    """An ApprovalStore stand-in whose card always comes back approved."""
    from unittest.mock import AsyncMock, MagicMock

    store = MagicMock()
    resolved = MagicMock(chosen_option="Approve", status="approved")
    store.wait_for_decision = AsyncMock(return_value=resolved)
    return store


def rejecting_store():
    """An ApprovalStore stand-in whose card always comes back rejected."""
    from unittest.mock import AsyncMock, MagicMock

    store = MagicMock()
    resolved = MagicMock(chosen_option="Reject", status="rejected")
    store.wait_for_decision = AsyncMock(return_value=resolved)
    return store


@pytest.fixture
def sample_provisioned_default(monkeypatch):
    """One provisioned default schedule, for testing the mechanism.

    North ships none (a fresh install starts with no schedules of its own), so the
    tests that cover seeding, editing and deleting a provisioned default supply one.
    """
    from jobs import scheduler

    entry = scheduler.CronEntry(
        name="morning_digest",
        label="Morning digest",
        description="A sample default.",
        agent="general",
        task="Compile the digest.",
        flow="morning-digest",
        hour=8,
        minute=0,
    )
    monkeypatch.setattr(scheduler, "PROVISIONED_CRON_ENTRIES", [entry])
    return entry


async def wait_until(condition, *, what: str, timeout: float = 5.0, task: asyncio.Future | None = None):
    """Wait in real time until *condition()* gives a true value, and return that value.

    Use it when a test waits for work in a thread, a subprocess or on a timer. A fixed number of
    `asyncio.sleep(0)` turns takes no real time, so such a wait fails on a slow CI runner. A
    zero-length sleep that only lets a task already scheduled run is still fine. If *task* ends
    first, the wait fails at once and says how the task ended.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        value = condition()
        if value:
            return value
        if task is not None and task.done():
            if task.cancelled():
                ended = "it was cancelled"
            elif task.exception() is not None:
                ended = f"it raised {task.exception()!r}"
            else:
                ended = f"it returned {task.result()!r}"
            raise AssertionError(f"{what} did not happen: the task ended first ({ended})")
        if loop.time() >= deadline:
            raise AssertionError(f"{what} did not happen within {timeout:g} s")
        await asyncio.sleep(0.01)


async def started_pid(pid_file: Path, timeout: float = 5.0) -> int:
    """The pid a test command wrote to *pid_file*, once it has written it."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        text = pid_file.read_text().strip() if pid_file.exists() else ""
        if text:
            return int(text)
        await asyncio.sleep(0.05)
    raise AssertionError(f"the command never wrote {pid_file}")


def is_running(pid: int) -> bool:
    """True while *pid* exists and is not a zombie waiting to be reaped (ps works on macOS and Linux)."""
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")
