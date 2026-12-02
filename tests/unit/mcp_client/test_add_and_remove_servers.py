"""You add, remove and start again an MCP server while north runs.

Before, the only way to connect a server was to write `~/.north/mcp.json` by hand and start north again.
Settings has the list now, so the manager adds a server that starts, forgets one you remove, and starts
again one that failed.
"""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import pytest

from mcp_client.client import McpError
from mcp_client.manager import FAILED, OFF, RUNNING, McpManager
from mcp_client.models import McpToolDefinition
from tools.registry import ToolRegistry
from tools.specialized.mcp_readings import NOT_READ, ToolReadings

FAKE = str(Path(__file__).parent / "fake_mcp_server.py")
SEARCH = "mcp__gmail__search_gmail_messages"


def _fake(**keys: str) -> dict:
    return {"command": sys.executable, "args": [FAKE], "env": keys}


def _file(home: Path) -> dict:
    return json.loads((home / "mcp.json").read_text(encoding="utf-8"))


def _states(manager: McpManager) -> dict[str, str]:
    return {server.name: server.state for server in manager.servers()}


async def test_a_server_you_add_starts_and_is_kept_with_the_rest_of_your_file(tmp_path: Path, move_north_home) -> None:
    home = move_north_home(tmp_path)
    yours = {"mcpServers": {"notes": {"command": "notes-mcp", "disabled": True}}, "comment": "mine"}
    (home / "mcp.json").write_text(json.dumps(yours), encoding="utf-8")
    registry, manager = ToolRegistry(auto_register=False), McpManager()

    try:
        await manager.add("gmail", _fake(TOKEN="value-of-the-token"), registry)

        assert SEARCH in registry.all_tool_names()
        assert _states(manager) == {"gmail": RUNNING, "notes": OFF}
        assert _file(home) == {
            "mcpServers": {
                "notes": yours["mcpServers"]["notes"],
                "gmail": {"command": sys.executable, "args": [FAKE], "env": {"TOKEN": "value-of-the-token"}},
            },
            "comment": "mine",
        }
        mode = stat.S_IMODE((home / "mcp.json").stat().st_mode)
        assert mode == 0o600, "the file can hold keys, so only you can read it"
    finally:
        await manager.close_all()


async def test_a_server_that_does_not_start_is_not_kept(tmp_path: Path, move_north_home) -> None:
    home = move_north_home(tmp_path)
    registry, manager = ToolRegistry(auto_register=False), McpManager()

    with pytest.raises(McpError, match="its command '/opt/no-such/crm-mcp' was not found"):
        await manager.add("crm", {"command": "/opt/no-such/crm-mcp"}, registry)

    assert not (home / "mcp.json").exists()
    assert manager.servers() == [] and registry.unavailable() == {}


async def test_a_second_server_with_a_name_you_used_is_refused(tmp_path: Path, move_north_home) -> None:
    home = move_north_home(tmp_path)
    (home / "mcp.json").write_text(json.dumps({"mcpServers": {"gmail": {"command": "gmail-mcp"}}}), encoding="utf-8")

    with pytest.raises(ValueError, match="already exists"):
        await McpManager().add("gmail", _fake(), ToolRegistry(auto_register=False))


async def test_an_entry_that_cannot_be_a_server_is_refused_with_the_rule(tmp_path: Path, move_north_home) -> None:
    move_north_home(tmp_path)

    with pytest.raises(ValueError, match=r"^a hosted MCP server's url must be https \(or http on this machine\)$"):
        await McpManager().add("crm", {"url": "http://example.com/mcp"}, ToolRegistry(auto_register=False))


async def test_north_does_not_write_over_a_file_it_cannot_read(tmp_path: Path, move_north_home) -> None:
    home = move_north_home(tmp_path)
    (home / "mcp.json").write_text('{"mcpServers": {"gmail": ', encoding="utf-8")
    registry = ToolRegistry(auto_register=False)

    with pytest.raises(McpError, match="correct the file first"):
        await McpManager().add("mail", _fake(), registry)

    assert (home / "mcp.json").read_text(encoding="utf-8") == '{"mcpServers": {"gmail": '
    assert registry.all_tool_names() == set(), "a server north could not keep is stopped"


async def test_a_server_you_remove_stops_and_nothing_of_it_stays(tmp_path: Path, move_north_home) -> None:
    home = move_north_home(tmp_path)
    registry, manager = ToolRegistry(auto_register=False), McpManager()
    await manager.add("gmail", _fake(), registry)
    manager.register_tools(registry)  # north registers a server's tools two times at startup

    assert await manager.remove("gmail", registry) is True

    assert registry.all_tool_names() == set()
    assert manager.servers() == [] and _file(home) == {"mcpServers": {}}
    assert await manager.remove("gmail", registry) is False, "there is nothing more to remove"


async def test_a_server_that_failed_starts_again_when_you_ask(tmp_path: Path, move_north_home) -> None:
    home = move_north_home(tmp_path)
    command = tmp_path / "gmail-mcp"
    (home / "mcp.json").write_text(json.dumps({"mcpServers": {"gmail": {"command": str(command)}}}), encoding="utf-8")
    registry, manager = ToolRegistry(auto_register=False), McpManager()
    await manager.start_all(registry)
    failed = manager.servers()[0]

    command.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}"\n', encoding="utf-8")
    command.chmod(0o755)
    try:
        assert await manager.restart("gmail", registry) is True

        assert (failed.state, failed.detail) == (FAILED, f"its command '{command}' was not found")
        assert _states(manager) == {"gmail": RUNNING} and registry.unavailable() == {}
        assert SEARCH in registry.all_tool_names()
        assert await manager.restart("calendar", registry) is False, "no server has that name"
    finally:
        await manager.close_all()


class _SendingClient:
    """An MCP client that started and offers one changing tool."""

    lost = None

    def __init__(self, name: str, config: object) -> None:
        self.tools = [McpToolDefinition(name="send_message")]

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None


async def test_removing_a_server_forgets_your_answers(tmp_path: Path, move_north_home, monkeypatch) -> None:
    """Another server can get the same name later. Your answer for the old one must not stand for it."""
    move_north_home(tmp_path)
    monkeypatch.setattr("mcp_client.manager.McpClient", _SendingClient)
    readings = ToolReadings(tmp_path / "tools.db")
    registry, manager = ToolRegistry(auto_register=False), McpManager(readings=readings)
    await manager.add("mail", _fake(), registry)
    yours = registry.get("mcp__mail__send_message").correct_reading(sends=False, spends=False)

    await manager.remove("mail", registry)
    await manager.add("mail", _fake(), registry)

    assert yours.sends is False and registry.get("mcp__mail__send_message").reading is NOT_READ
