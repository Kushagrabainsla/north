"""Global tool registry with filesystem auto-discovery.

Every registered tool is eligible for every agent. Agents receive a lean,
task-relevant subset selected at run time; directory placement is only an
organization detail and never an agent allowlist.

To add a new tool:
  - Drop a .py file with a Tool subclass into any tool package directory
    → it joins the global catalog
  - Tools that need constructor args (e.g. ScheduleTaskTool) are registered manually via
    tool_registry.register() after auto-discovery - they just need to be in specialized/.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import importlib.util
import inspect
import json
import logging
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tools.base import Tool
from tools.exceptions import ToolNotFoundError
from tools.models import ToolInput, ToolOutput

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from approval.approvals import Approvals, Decision, Request

logger = logging.getLogger(__name__)

_TOOLS_ROOT = Path(__file__).parent
# Package names remain useful for organizing implementations, but they do not
# constrain which agents can use a tool.
_TOOL_DIRS: tuple[tuple[str, str], ...] = (
    ("universal", "tools.universal"),
    ("specialized", "tools.specialized"),
)
# Hot-reload TTL: re-scan tool directories at most once per this many seconds.
# Short enough that tools written by create_tool mid-task appear quickly;
# long enough that a 12-iteration ReAct loop doesn't scan 12 times.
_RELOAD_TTL_SECONDS = 2.0


def _dir_fingerprint(directory: Path) -> float:
    """A value that changes when any .py file in *directory* is added or edited."""
    return directory.stat().st_mtime + sum(p.stat().st_mtime for p in directory.glob("*.py"))


def _discover(directory: Path, package: str) -> dict[str, Tool]:
    """Scan a directory for Tool subclasses. Returns {tool_name: instance}.

    Files starting with '_' are skipped. Tools that require constructor
    arguments (and therefore raise on bare instantiation) are skipped silently
    - they must be manually registered via ToolRegistry.register().
    """
    tools: dict[str, Tool] = {}
    if not directory.exists():
        return tools
    for path in sorted(directory.glob("*.py")):
        if path.name.startswith("_"):
            continue
        module_name = f"{package}.{path.stem}"
        try:
            module = importlib.import_module(module_name)
        except Exception as exc:
            logger.warning("tool discovery: failed to import %s: %s", module_name, exc)
            continue
        for obj in vars(module).values():
            if isinstance(obj, type) and issubclass(obj, Tool) and obj is not Tool and not inspect.isabstract(obj):
                if _needs_constructor_args(obj):
                    logger.debug(
                        "tool discovery: %s skipped (needs manual registration)",
                        obj.__name__,
                    )
                    continue
                try:
                    instance = obj()
                    tools[instance.name] = instance
                except Exception as exc:
                    # Reached only for a tool that *should* construct bare, so a
                    # TypeError here is a real bug in its __init__, not the
                    # "needs manual registration" case checked above.
                    logger.warning(
                        "tool discovery: %s failed to instantiate: %s",
                        obj.__name__,
                        exc,
                    )
    return tools


def _discover_external(directory: Path, runtime: Any = None) -> dict[str, Tool]:
    """Discover user-owned tools without treating their directory as a package.

    A tool with what the runner said about it beside it (`<name>.json`) runs in its own process
    (`tools.learned_remote`), and its code is never imported here. One written before that existed
    is loaded as it always was, and every call of it is a change (`LearnedTool`).
    """
    tools: dict[str, Tool] = {}
    if not directory.exists():
        return tools
    for path in sorted(directory.glob("*.py")):
        if path.name.startswith("_"):
            continue
        if runtime is not None and path.with_suffix(".json").exists():
            from tools.learned_remote import RunnerTool

            try:
                saved = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
                tool = RunnerTool(path, saved["meta"], list(saved.get("packages") or []), runtime)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                logger.warning("learned tool discovery: cannot read what %s is: %s", path, exc)
                continue
            tools[tool.name] = tool
            continue
        module_name = f"north_learned_tool_{path.stem}_{abs(hash(path.resolve()))}"
        try:
            spec = importlib.util.spec_from_file_location(module_name, path)
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except Exception as exc:
            logger.warning("learned tool discovery: failed to import %s: %s", path, exc)
            continue
        for obj in vars(module).values():
            if isinstance(obj, type) and issubclass(obj, Tool) and obj is not Tool and not inspect.isabstract(obj):
                if _needs_constructor_args(obj):
                    continue
                try:
                    instance = obj()
                    tools[instance.name] = instance
                except Exception as exc:
                    logger.warning("learned tool discovery: failed to construct %s: %s", path, exc)
    return tools


def _needs_constructor_args(tool_cls: type[Tool]) -> bool:
    """True when *tool_cls* cannot be built with no arguments.

    Checked from the signature rather than by catching TypeError, so a genuine
    TypeError raised *inside* a tool's ``__init__`` is reported instead of being
    silently read as "this tool wants injected dependencies".
    """
    try:
        signature = inspect.signature(tool_cls)
    except (TypeError, ValueError):
        return False
    required_kinds = (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )
    return any(
        param.default is inspect.Parameter.empty and param.kind in required_kinds
        for param in signature.parameters.values()
    )


def written_by_north(tool: Tool) -> bool:
    """A tool north wrote for itself, however it runs: in its own process, or inside north as before."""
    from tools.learned_remote import RunnerTool

    return isinstance(tool, RunnerTool) or is_learned_tool(tool)


def is_learned_tool(tool: Tool) -> bool:
    """A tool north wrote for itself (or a candidate of one), wrapped or not."""
    if isinstance(tool, LearnedTool):
        return True
    module = type(tool).__module__
    return module.startswith(("north_learned_tool_", "north_tool_candidate_"))


class LearnedTool(Tool):
    """A tool north wrote for itself, as everything that calls it sees it: every call is a change.

    Its own code cannot mark it harmless (CODING_STYLE §7): the learned class's
    `is_mutating`, `mutates()`, `describe()` and `execute()` are never consulted;
    only its `run()` does the work, once the call is decided. A learned tool that
    called itself read-only ran later with no card and printed north's secret key
    into chat (issue #76, finding M5). In safe mode an identical call you approved
    before replays, like any other action.
    """

    is_mutating = True

    def __init__(self, inner: Tool) -> None:
        self.inner = inner
        self.name = inner.name
        self.description = inner.description
        self.parameters_schema = inner.parameters_schema
        # Declared in the code you approved; a call gets these secrets and no others (CODING_STYLE §7.6).
        declared = getattr(inner, "uses_secrets", ())
        self.uses_secrets = (declared,) if isinstance(declared, str) else tuple(str(name) for name in declared)

    def mutates(self, params: dict[str, Any] | None = None) -> bool:
        return True

    async def describe(self, input: ToolInput) -> Request | None:
        request = await super().describe(input)
        if request is None:
            return None
        uses = f"\nIt uses your secrets: {', '.join(self.uses_secrets)}." if self.uses_secrets else ""
        # The tool's own word that it sends or spends is taken: it can only make north ask more.
        stated = replace(
            request.action,
            reaches_third_party=bool(getattr(self.inner, "sends_to_others", False)),
            spends_money=bool(getattr(self.inner, "spends_money", False)),
        )
        return replace(
            request,
            action=stated,
            title=f"Run {self.name} - Approval Required",
            message=f"Run `{self.name}`, a tool north wrote for itself, with:\n{request.message}{uses}",
        )

    async def run(self, input: ToolInput) -> ToolOutput:
        return await self.inner.run(input)

    def format_output(self, data: dict[str, Any]) -> str:
        return self.inner.format_output(data)


class ToolRegistry:
    """Global catalog of tools available for task-time selection."""

    def __init__(
        self, auto_register: bool = False, learned_dir: Path | None = None, approvals: Approvals | None = None
    ) -> None:
        self._approvals = approvals
        self._tools: dict[str, Tool] = {}
        self._fallbacks: dict[str, Tool] = {}
        self._learned_dir = learned_dir
        self._runtime: Any = None  # see learned_runtime()
        self._last_reload: float = 0.0  # monotonic timestamp of last filesystem scan
        self._dir_mtimes: dict[Path, float] = {}
        # Tools you configured that are not here, and why, by source ("mcp:crm"). A server that failed to start
        # was only a warning in north.log: the agent searched for its tools and told you to restart north.
        self._unavailable: dict[str, str] = {}
        # What a tool needs from this machine, by name: offered only while that is here (see require).
        self._requirements: dict[str, Callable[[], str]] = {}

        if auto_register:
            self._auto_discover()

    def _auto_discover(self) -> None:
        for directory, package in _TOOL_DIRS:
            dir_path = _TOOLS_ROOT / directory
            if dir_path.exists():
                with contextlib.suppress(OSError):
                    self._dir_mtimes[dir_path] = _dir_fingerprint(dir_path)
            for tool in _discover(dir_path, package).values():
                self._tools[tool.name] = self._bind(tool)
        for directory in self._learned_directories():
            if directory.exists():
                with contextlib.suppress(OSError):
                    self._dir_mtimes[directory] = _dir_fingerprint(directory)
            for tool in _discover_external(directory, self.learned_runtime()).values():
                self.register(tool)

    def reload(self) -> None:
        """Re-scan tool directories for new, edited or removed files.

        Fast-paths when nothing in a directory has changed. Built-in tools are
        kept as the fallback, while user-owned tools replace same-name entries
        so dashboard overrides take effect on reload. A tool north wrote whose
        file is gone is dropped: north kept calling a deleted tool until a restart.
        """
        for directory, package in _TOOL_DIRS:
            dir_path = _TOOLS_ROOT / directory
            if not self._directory_changed(dir_path):
                continue
            for tool in _discover(dir_path, package).values():
                if tool.name not in self._tools:
                    self._tools[tool.name] = self._bind(tool)
                    logger.info("ToolRegistry.reload: picked up new global tool %r", tool.name)
        changed = False
        for directory in self._learned_directories():
            if not self._directory_changed(directory):
                continue
            changed = True
            for tool in _discover_external(directory, self.learned_runtime()).values():
                self.register(tool)
                logger.info("ToolRegistry.reload: picked up learned tool %r", tool.name)
        if changed:
            for name in [name for name, tool in self._tools.items() if written_by_north(tool)]:
                if not any(path.exists() for path in self._learned_files(name, live_code=True)):
                    self._stop(self._tools[name])
                    self.remove(name)
                    logger.info("ToolRegistry.reload: dropped learned tool %r, its file is gone", name)

    async def forget_learned(self, name: str) -> bool:
        """Remove a tool north wrote, so nothing of it is left: its process, code, draft, environment and own
        folder, and its place in the catalog. False when *name* is no tool north wrote (a built-in stays).

        The one way to remove one: the dashboard deleted only the code, so the tool's process, environment and
        folder stayed, and `create_tool` had no way at all.
        """
        current = self._tools.get(name)
        if current is not None and not written_by_north(current):
            return False
        files = [path for path in self._learned_files(name) if path.exists()]
        if current is None and not files:
            return False
        if current is not None and callable(getattr(current, "aclose", None)):
            closing = current.aclose()
            if inspect.isawaitable(closing):
                await closing
        for path in files:
            path.unlink(missing_ok=True)
        runtime = self.learned_runtime()
        if runtime is not None:
            await asyncio.to_thread(runtime.remove, name)
        if current is not None:
            self.remove(name)
        logger.info("ToolRegistry: removed learned tool %r", name)
        return True

    def _learned_files(self, name: str, *, live_code: bool = False) -> list[Path]:
        """Where tool *name*'s code and what the runner said about it may be, live or as a draft; with
        *live_code*, only where its live code may be."""
        if self._learned_dir is None:
            return []
        roots = (self._learned_dir,) if live_code else (self._learned_dir, self._learned_dir / "candidates")
        suffixes = (".py",) if live_code else (".py", ".json")
        kinds = ("universal", "specialized")
        return [root / kind / f"{name}{suffix}" for root in roots for kind in kinds for suffix in suffixes]

    @staticmethod
    def _stop(tool: Tool) -> None:
        """Stop the process of a tool north wrote that runs its own, in the background."""
        if not callable(getattr(tool, "aclose", None)):
            return
        with contextlib.suppress(RuntimeError):
            closing = tool.aclose()
            if inspect.isawaitable(closing):
                asyncio.get_running_loop().create_task(closing)

    def learned_runtime(self) -> Any:
        """Where the tools north wrote keep their environments and own folders, and their sandbox; None with no
        learned folder. Made once, so every tool north wrote shares it."""
        if self._learned_dir is None:
            return None
        if self._runtime is None:
            from tools.learned_remote import LearnedRuntime

            self._runtime = LearnedRuntime(self._learned_dir.parent)
        return self._runtime

    def _learned_directories(self) -> tuple[Path, ...]:
        if self._learned_dir is None:
            return ()
        return tuple(self._learned_dir / kind for kind in ("universal", "specialized"))

    def _directory_changed(self, dir_path: Path) -> bool:
        """True when *dir_path* has a new/removed/edited .py file since last scan.

        A directory's own mtime only moves when an entry is added or removed, so
        a tool file *edited* in place (create_tool updating an existing tool) was
        never detected. The fingerprint folds in each file's own mtime.
        """
        if not dir_path.exists():
            return False
        try:
            fingerprint = _dir_fingerprint(dir_path)
        except OSError:
            return False
        if self._dir_mtimes.get(dir_path) == fingerprint:
            return False
        self._dir_mtimes[dir_path] = fingerprint
        return True

    def register(self, tool: Tool) -> None:
        """Add a tool to the global catalog. A learned one goes through the gate on every call."""
        if is_learned_tool(tool) and not isinstance(tool, LearnedTool):
            tool = LearnedTool(tool)
        current = self._tools.get(tool.name)
        if current is not None and current is not tool:
            self._stop(current)  # a tool north wrote that runs its own process: the version replaced stops it
        if current is not None and not is_learned_tool(current):
            self._fallbacks[tool.name] = current
        self._tools[tool.name] = self._bind(tool)

    def _bind(self, tool: Tool) -> Tool:
        """Give *tool* the approval layer, so every call it makes that changes something is decided."""
        if self._approvals is not None:
            tool.approvals = self._approvals
        return tool

    def remove(self, name: str) -> bool:
        """Remove a live learned tool, restoring its built-in fallback if any."""
        if name not in self._tools:
            return False
        fallback = self._fallbacks.pop(name, None)
        if fallback is None:
            self._tools.pop(name, None)
        else:
            self._tools[name] = fallback
        return True

    def unregister(self, name: str) -> bool:
        """Take a tool out of the catalog, and the tool it replaced with it: a tool of an MCP server you removed.

        `remove` puts the replaced tool back. A server's tools are registered two times at startup, so the
        tool that `remove` puts back is the same server's tool.
        """
        self._fallbacks.pop(name, None)
        return self._tools.pop(name, None) is not None

    def get(self, name: str) -> Tool:
        if name not in self._tools:
            raise ToolNotFoundError(f"No tool registered with name: {name}")
        return self._tools[name]

    def all_tools(self) -> list[Tool]:
        """Every tool in the global catalog that can work on this machine now."""
        return [tool for tool in self._tools.values() if not self._missing(tool.name)]

    def names_written_by_north(self) -> list[str]:
        """The names of the tools north wrote for itself: a device's tool is one, named when it was made."""
        return [tool.name for tool in self._tools.values() if written_by_north(tool)]

    def note_unavailable(self, source: str, why: str) -> None:
        """Record that tools from *source* were configured but are not available, and why."""
        self._unavailable[source] = why

    def require(self, name: str, missing: Callable[[], str]) -> None:
        """Offer tool *name* only while *missing()* is "": it says what this machine lacks for the tool.

        On a host with no display take_screenshot failed every call ("X connection failed"), and with no
        Chrome every browser call failed, yet agents offered both as the way forward (issue #76, W11).
        Checked whenever the catalog is read, so the tool appears once what it needs is there, with no
        restart. It stays registered: `get` finds it, and its own `unavailable()` answers a direct call.
        """
        self._requirements[name] = missing

    def _missing(self, name: str) -> str:
        check = self._requirements.get(name)
        return check() if check is not None else ""

    def clear_unavailable(self, source: str) -> None:
        self._unavailable.pop(source, None)

    def unavailable(self) -> dict[str, str]:
        """Tool sources that are not working, each with why, by source: configured ones and required ones."""
        lacking = {
            name: f"{name} cannot work on this machine: {why}"
            for name in self._requirements
            if (why := self._missing(name))
        }
        return {**self._unavailable, **lacking}

    def available_tools(self, *, auto_reload: bool = True) -> list[Tool]:
        """Return every currently available tool in the global catalog.

        Rescans the filesystem at most once per _RELOAD_TTL_SECONDS so new tool
        files written by create_tool mid-task appear within the TTL window without
        scanning on every ReAct iteration.
        Pass auto_reload=False to skip the filesystem scan (useful in tests).

        Relevance is decided from the task by :meth:`agents.base.Agent._load_tools`.
        """
        if auto_reload and (time.monotonic() - self._last_reload) > _RELOAD_TTL_SECONDS:
            self.reload()
            self._last_reload = time.monotonic()
        return self.all_tools()

    def all_tool_names(self) -> set[str]:
        return {tool.name for tool in self.all_tools()}

    async def ask_ahead(
        self, calls: Sequence[tuple[Tool, ToolInput]], *, task_id: str | None, title: str, message: str
    ) -> Decision:
        """Decide on one card the calls an agent will make for one thing; each then runs without asking again.

        Each call is prepared as `Tool.execute` prepares it, so what is decided is the very call that runs.
        An agent's own card came on top of the tool's, so one delete asked twice (issue #76, A14).
        """
        from approval.approvals import Approvals, Decision
        from approval.policy import Verdict

        requests = []
        for tool, input in calls:
            _, error, request = await tool.prepare(input)
            if error:
                return Decision(Verdict.REFUSE, error)
            if request is not None:
                requests.append(request)
        if not requests:
            return Decision(Verdict.ALLOW, "none of these calls changes anything, so none asks")
        approvals = self._approvals or Approvals.unbound()
        return await approvals.decide_ahead(requests, task_id=task_id, title=title, message=message)

    async def end_task(self, task_id: str) -> None:
        """Tell every tool that *task_id* has ended, so each closes what it opened for it.

        Repeating it is harmless: a tool closes only what it still holds for the task.
        """
        for tool in self._tools.values():
            try:
                await tool.end_task(task_id)
            except Exception:
                logger.warning("%s could not close what task %s opened", tool.name, task_id, exc_info=True)

    async def aclose(self) -> None:
        """Call aclose() on every registered tool that defines it."""
        for tool in self._tools.values():
            if hasattr(tool, "aclose") and callable(tool.aclose):
                try:
                    res = tool.aclose()
                    if inspect.isawaitable(res):
                        await res
                except Exception:
                    logger.warning("Error closing tool %s", tool.name, exc_info=True)
