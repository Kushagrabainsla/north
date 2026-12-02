"""Manager for discovering MCP configurations and orchestrating client lifecycles."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from mcp_client.client import McpClient
from mcp_client.models import McpConfigFile, McpServerConfig
from tools.specialized.mcp_tool import McpTool

if TYPE_CHECKING:
    from tools.registry import ToolRegistry
    from tools.specialized.mcp_readings import ToolReadings

logger = logging.getLogger(__name__)

# How a server that failed to start is named among the registry's unavailable sources.
UNAVAILABLE_PREFIX = "mcp:"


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

    def find_config_files(self) -> list[Path]:
        """Return list of candidate MCP configuration files in priority order."""
        candidates: list[Path] = []
        # 1. Global config in north's home: <NORTH_HOME>/mcp.json
        from config.settings import settings

        global_cfg = settings.north_home / "mcp.json"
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

    def load_configs(self) -> dict[str, McpServerConfig]:
        """Merge server configurations from all found config files."""
        servers: dict[str, McpServerConfig] = {}
        for path in self.find_config_files():
            try:
                data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
                cfg = McpConfigFile.model_validate(data)
                for name, srv in cfg.mcp_servers.items():
                    if not srv.disabled:
                        servers[name] = srv
            except Exception:
                logger.warning("Failed to load MCP config from %s", path, exc_info=True)
        return servers

    async def start_all(self, registry: ToolRegistry | None = None) -> None:
        """Start all enabled MCP servers at once, offering each one's tools in *registry* as soon as it is up.

        One after another, a server that never answered held north's startup for
        its whole timeout, each in turn (36 s with one hung server in the issue
        #76 test), and was then left running as north's child.
        """
        configs = {name: cfg for name, cfg in self.load_configs().items() if name not in self._clients}
        await asyncio.gather(*(self._start(name, cfg, registry) for name, cfg in configs.items()))

    async def _start(self, name: str, config: McpServerConfig, registry: ToolRegistry | None = None) -> None:
        client = McpClient(name, config)
        try:
            await client.start()
        except asyncio.CancelledError:
            await client.close()  # north is stopping while this server starts
            raise
        except Exception as exc:
            logger.warning("Failed to start MCP server %r; stopping it", name, exc_info=True)
            await client.close()
            if registry is not None:
                registry.note_unavailable(
                    f"{UNAVAILABLE_PREFIX}{name}",
                    f"MCP server '{name}' is configured in mcp.json but failed to start: {_why(exc, config)}",
                )
            return
        self._clients[name] = client
        logger.info("Started MCP server %r with %d tools", name, len(client.tools))
        await self._read(name, client)
        if registry is not None:
            registry.clear_unavailable(f"{UNAVAILABLE_PREFIX}{name}")
            for tool_def in client.tools:
                registry.register(McpTool(name, client, tool_def, self._readings))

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
