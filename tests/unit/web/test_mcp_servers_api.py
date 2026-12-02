"""Settings lists your MCP servers, and adds, removes and starts one again.

North ships no server: each one is one you connected. The panel must never give back the value of a key.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

from mcp_client.manager import McpManager
from mcp_client.models import McpServerConfig
from orchestrator.api_context import ApiServices, bind_services
from tools.registry import ToolRegistry
from web import mcp_servers as panel

FAKE = str(Path(__file__).parents[1] / "mcp_client" / "fake_mcp_server.py")


@pytest.fixture
async def services(tmp_path: Path, move_north_home):
    move_north_home(tmp_path)
    manager = McpManager()
    with bind_services(ApiServices(tool_registry=ToolRegistry(auto_register=False), mcp_manager=manager)):
        yield
    await manager.close_all()


def _add(name: str = "gmail", target: str = "", keys: str = "") -> panel.ServerAdd:
    return panel.ServerAdd(name=name, target=target or f'"{sys.executable}" "{FAKE}"', keys=keys)


async def test_a_server_you_add_is_listed_with_its_tools_and_never_with_a_key_s_value(services, tmp_path) -> None:
    added = await panel.add_server(_add(keys="GMAIL_TOKEN=value-of-the-token\n\nREGION = eu"))
    listed = await panel.list_servers()

    assert listed == {"servers": [added]}
    assert (added["name"], added["kind"], added["state"]) == ("gmail", "local", "running")
    assert added["target"] == f"{sys.executable} {FAKE}"
    assert added["keys"] == ["GMAIL_TOKEN", "REGION"]
    assert "value-of-the-token" not in json.dumps(listed)
    assert [(tool["title"], tool["mutating"], tool["reading"]) for tool in added["tools"]] == [
        ("get_gmail_message_content", False, None),
        ("search_gmail_messages", False, None),
    ]
    saved = json.loads((tmp_path / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]["gmail"]
    assert saved["env"] == {"GMAIL_TOKEN": "value-of-the-token", "REGION": "eu"}


async def test_a_server_that_does_not_start_is_refused_with_the_reason(services, tmp_path) -> None:
    with pytest.raises(HTTPException) as refused:
        await panel.add_server(_add(name="crm", target="/opt/no-such/crm-mcp --stdio"))

    assert refused.value.status_code == 422
    assert refused.value.detail == "North did not add 'crm': its command '/opt/no-such/crm-mcp' was not found."
    assert await panel.list_servers() == {"servers": []}
    assert not (tmp_path / "mcp.json").exists()


@pytest.mark.parametrize(
    ("body", "status", "says"),
    [
        ({"name": "My Server"}, 422, "A name is lowercase letters"),
        ({"keys": "TOKEN"}, 422, "as NAME=value"),
        ({"target": 'npx "server'}, 422, "Check its quotes"),
        ({"target": "http://example.com/mcp"}, 422, "must be https"),
    ],
)
async def test_what_north_cannot_use_is_refused_before_anything_starts(services, body, status, says) -> None:
    with pytest.raises(HTTPException) as refused:
        await panel.add_server(_add(**body))

    assert refused.value.status_code == status and says in refused.value.detail
    assert await panel.list_servers() == {"servers": []}


async def test_a_name_you_used_is_refused(services) -> None:
    await panel.add_server(_add())

    with pytest.raises(HTTPException) as refused:
        await panel.add_server(_add())

    assert refused.value.status_code == 409
    assert refused.value.detail == "There is already an MCP server named 'gmail'."


async def test_a_server_you_remove_is_gone_and_its_tools_with_it(services, tmp_path) -> None:
    await panel.add_server(_add())

    await panel.remove_server("gmail")
    with pytest.raises(HTTPException) as unknown:
        await panel.remove_server("gmail")

    assert await panel.list_servers() == {"servers": []}
    assert json.loads((tmp_path / "mcp.json").read_text(encoding="utf-8")) == {"mcpServers": {}}
    assert unknown.value.status_code == 404


async def test_starting_again_answers_with_the_server_as_it_is_now(services) -> None:
    await panel.add_server(_add())

    started = await panel.start_server("gmail")
    with pytest.raises(HTTPException) as unknown:
        await panel.start_server("calendar")

    assert (started["state"], len(started["tools"])) == ("running", 2)
    assert unknown.value.status_code == 404


def test_a_hosted_server_s_address_is_shown_with_no_query() -> None:
    """Some hosted servers take their key in the address. The list must not show it."""
    hosted = McpServerConfig(url="https://mcp.example.com/v1/mcp?api_key=value-of-the-key")

    assert panel._target(hosted) == "https://mcp.example.com/v1/mcp"
