"""Manager for discovering MCP configurations and orchestrating client lifecycles."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from mcp_client.client import McpClient, McpError
from mcp_client.models import McpConfigFile, McpServerConfig
from tools.specialized.mcp_tool import McpTool

if TYPE_CHECKING:
    from tools.registry import ToolRegistry
    from tools.specialized.mcp_readings import ToolReadings

logger = logging.getLogger(__name__)

# How a server that failed to start is named among the registry's unavailable sources.
UNAVAILABLE_PREFIX = "mcp:"

# What a configured server is doing now.
RUNNING = "running"
STARTING = "starting"
FAILED = "failed"
# `"disabled": true` in the config file.
OFF = "off"
# In the config file, but north has not started it: it was written there after north started.
NOT_STARTED = "not_started"


@dataclass(frozen=True)
class ServerState:
    """One configured server, and what it is doing now."""

    name: str
    config: McpServerConfig
    state: str
    # Why it is not running, when it failed.
    detail: str = ""


def _why(exc: BaseException, config: McpServerConfig) -> str:
    """Why a server did not start, in words the user and the agent can act on."""
    causes = [exc, exc.__cause__]
    if any(isinstance(cause, FileNotFoundError) for cause in causes):
        return f"its command {config.command!r} was not found"
    if any(isinstance(cause, TimeoutError) for cause in causes):
        return "it did not answer in time"
    return str(exc) or type(exc).__name__


class McpManager:
    """Discovers MCP server configurations and manages their client instances."""

    def __init__(self, workspace_root: Path | None = None, readings: ToolReadings | None = None) -> None:
        self.workspace_root = workspace_root
        # What each changing tool sends or spends. Without it, each such tool counts as one that sends.
        self._readings = readings
        self._clients: dict[str, McpClient] = {}
        self._starting: set[str] = set()
        # Why each server that did not start failed, by name.
        self._failed: dict[str, str] = {}
        # One add, remove or restart at a time: two at once could start one server two times.
        self._changing = asyncio.Lock()

    def _home_file(self) -> Path:
        """The user's own config file. It is the only one north writes."""
        from config.settings import settings

        return settings.north_home / "mcp.json"

    def find_config_files(self) -> list[Path]:
        """Return list of candidate MCP configuration files in priority order."""
        candidates: list[Path] = []
        # 1. Global config in north's home: <NORTH_HOME>/mcp.json
        global_cfg = self._home_file()
        if global_cfg.is_file():
            candidates.append(global_cfg)

        # 2. Workspace config in <workspace>/.north/mcp.json or <workspace>/mcp.json
        if self.workspace_root and self.workspace_root.is_dir():
            ws_dot_north = self.workspace_root / ".north" / "mcp.json"
            if ws_dot_north.is_file():
                candidates.append(ws_dot_north)
            ws_mcp = self.workspace_root / "mcp.json"
            if ws_mcp.is_file() and ws_mcp not in candidates:
                candidates.append(ws_mcp)

        return candidates

    def _configured(self) -> Iterator[tuple[str, McpServerConfig]]:
        """Each server of each config file, in file order: the ones that are off too."""
        for path in self.find_config_files():
            try:
                data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
                yield from McpConfigFile.model_validate(data).mcp_servers.items()
            except Exception:
                logger.warning("Failed to load MCP config from %s", path, exc_info=True)

    def load_configs(self) -> dict[str, McpServerConfig]:
        """Merge server configurations from all found config files."""
        return {name: srv for name, srv in self._configured() if not srv.disabled}

    def servers(self) -> list[ServerState]:
        """Each configured server and what it is doing now, by name."""
        known = dict(self._configured())
        enabled = self.load_configs()
        rows: list[ServerState] = []
        for name in sorted(known):
            config = enabled.get(name)
            client = self._clients.get(name)
            if config is None:
                rows.append(ServerState(name, known[name], OFF))
            elif name in self._starting:
                rows.append(ServerState(name, config, STARTING))
            elif client is not None and client.lost is not None:
                rows.append(ServerState(name, config, FAILED, f"its connection ended: {client.lost}"))
            elif client is not None:
                rows.append(ServerState(name, config, RUNNING))
            elif name in self._failed:
                rows.append(ServerState(name, config, FAILED, self._failed[name]))
            else:
                rows.append(ServerState(name, config, NOT_STARTED))
        return rows

    async def start_all(self, registry: ToolRegistry | None = None) -> None:
        """Start all enabled MCP servers at once, offering each one's tools in *registry* as soon as it is up.

        One after another, a server that never answered held north's startup for
        its whole timeout, each in turn (36 s with one hung server in the issue
        #76 test), and was then left running as north's child.
        """
        configs = {name: cfg for name, cfg in self.load_configs().items() if name not in self._clients}
        await asyncio.gather(*(self._start(name, cfg, registry) for name, cfg in configs.items()))

    async def add(self, name: str, server: dict[str, Any], registry: ToolRegistry) -> None:
        """Start a server you named. When it starts, keep it in `<NORTH_HOME>/mcp.json` and offer its tools.

        *server* is its entry as mcp.json holds it. `ValueError` when it cannot be an entry, or the name is in
        use. A server that does not start is not kept: `McpError` says why, and nothing of it stays.
        """
        try:
            config = McpServerConfig.model_validate(server)
        except ValidationError as exc:
            raise ValueError(str(exc.errors()[0]["msg"]).removeprefix("Value error, ")) from None
        async with self._changing:
            if name in dict(self._configured()) or name in self._clients:
                raise ValueError(f"an MCP server named {name!r} already exists")
            self._starting.add(name)
            try:
                try:
                    client = await self._connect(name, config)
                except Exception as exc:
                    raise McpError(_why(exc, config)) from exc
                try:
                    await asyncio.to_thread(self._save, name, config)
                except BaseException:
                    await client.close()
                    raise
                await self._offer(name, client, registry)
            finally:
                self._starting.discard(name)

    async def remove(self, name: str, registry: ToolRegistry) -> bool:
        """Stop a server and forget it: its tools, north's readings of them, and its entry in `<NORTH_HOME>/mcp.json`.

        False when the user's own file has no server of that name. North removes nothing from another file.
        """
        async with self._changing:
            if not await asyncio.to_thread(self._save, name, None):
                return False
            await self._stop(name, registry)
            if self._readings is not None:
                await asyncio.to_thread(self._readings.forget, name)
            return True

    async def restart(self, name: str, registry: ToolRegistry) -> bool:
        """Start a server again from its entry in the config: one that failed, or one whose connection ended.

        False when no enabled server has that name.
        """
        async with self._changing:
            config = self.load_configs().get(name)
            if config is None:
                return False
            await self._stop(name, registry)
            await self._start(name, config, registry)
            return True

    async def reconnect(self, registry: ToolRegistry) -> dict[str, str]:
        """Start each server again that does not answer. Each server in use, with why it does not work, or ""."""
        for row in self.servers():
            if row.state == FAILED or (row.state == RUNNING and not await self._answers(row.name)):
                await self.restart(row.name, registry)
        return {row.name: row.detail for row in self.servers() if row.state in (RUNNING, FAILED)}

    async def _answers(self, name: str) -> bool:
        try:
            await self._clients[name].refresh_tools()
        except (McpError, KeyError):
            return False
        return True

    async def _connect(self, name: str, config: McpServerConfig) -> McpClient:
        """A started client for *config*. A server that does not start is closed, and the reason is raised."""
        client = McpClient(name, config)
        try:
            await client.start()
        except BaseException:  # also when north stops while this server starts
            await client.close()
            raise
        return client

    async def _start(self, name: str, config: McpServerConfig, registry: ToolRegistry | None = None) -> None:
        self._starting.add(name)
        try:
            try:
                client = await self._connect(name, config)
            except Exception as exc:
                logger.warning("Failed to start MCP server %r; stopping it", name, exc_info=True)
                self._failed[name] = _why(exc, config)
                if registry is not None:
                    registry.note_unavailable(
                        f"{UNAVAILABLE_PREFIX}{name}",
                        f"MCP server '{name}' is configured in mcp.json but failed to start: {self._failed[name]}",
                    )
                return
            await self._offer(name, client, registry)
        finally:
            self._starting.discard(name)

    async def _offer(self, name: str, client: McpClient, registry: ToolRegistry | None) -> None:
        """Keep a started client, read its new tools, and offer each tool in *registry*."""
        self._clients[name] = client
        self._failed.pop(name, None)
        logger.info("Started MCP server %r with %d tools", name, len(client.tools))
        await self._read(name, client)
        if registry is not None:
            registry.clear_unavailable(f"{UNAVAILABLE_PREFIX}{name}")
            for tool_def in client.tools:
                registry.register(McpTool(name, client, tool_def, self._readings))

    async def _stop(self, name: str, registry: ToolRegistry) -> None:
        """Close a server's client and take its tools, and the note of its failure, out of *registry*."""
        for tool in registry.all_tools():
            if isinstance(tool, McpTool) and tool.server_name == name:
                registry.unregister(tool.name)
        registry.clear_unavailable(f"{UNAVAILABLE_PREFIX}{name}")
        self._failed.pop(name, None)
        client = self._clients.pop(name, None)
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()

    def _save(self, name: str, config: McpServerConfig | None) -> bool:
        """Write one server into the user's own config file, or take it out (*config* is None).

        The rest of the file stays as it is. False when there was nothing to take out. The file can hold keys,
        so only the user can read it.
        """
        path = self._home_file()
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        except json.JSONDecodeError:
            data = None
        servers = data.setdefault("mcpServers", {}) if isinstance(data, dict) else None
        if not isinstance(servers, dict):
            # North does not write over a file it cannot read: the file can hold servers and keys.
            raise McpError(f"{path} is not a readable list of MCP servers; correct the file first")
        if config is None:
            if name not in servers:
                return False
            del servers[name]
        else:
            servers[name] = config.model_dump(exclude_defaults=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".partial")
        with os.fdopen(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as out:
            json.dump(data, out, indent=2)
            out.write("\n")
        os.replace(partial, path)
        return True

    async def _read(self, name: str, client: McpClient) -> None:
        """Read which of the server's new or changed tools send or spend, before any of them is offered.

        One model call for a server's tools, the first time north sees them. A failure is never a reason
        to withhold the tools: one that was not read counts as one that sends.
        """
        if self._readings is None:
            return
        try:
            await self._readings.read(name, client.tools)
        except Exception:
            logger.warning(
                "Could not read the tools of MCP server %r; each counts as one that sends", name, exc_info=True
            )

    def register_tools(self, registry: ToolRegistry) -> int:
        """Register all tools from active MCP clients into the given ToolRegistry."""
        registered_count = 0
        for name, client in self._clients.items():
            for tool_def in client.tools:
                mcp_tool = McpTool(name, client, tool_def, self._readings)
                registry.register(mcp_tool)
                registered_count += 1
        return registered_count

    async def close_all(self) -> None:
        """Close all running MCP clients."""
        for client in self._clients.values():
            with contextlib.suppress(Exception):
                await client.close()
        self._clients.clear()
