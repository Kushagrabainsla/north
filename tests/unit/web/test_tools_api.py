from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from mcp_client.client import McpClient
from mcp_client.models import McpToolDefinition
from orchestrator.api_context import ApiServices, bind_services
from tools.registry import ToolRegistry
from tools.specialized.mcp_readings import ToolReadings
from tools.specialized.mcp_tool import McpTool
from tools.universal.create_tool import _read_tool
from web import api as web_api


async def test_the_tools_page_shows_what_north_read_about_an_mcp_tool_and_takes_your_correction(tmp_path) -> None:
    """You see if north treats a tool as one that sends or spends, and one click corrects it."""
    readings = ToolReadings(tmp_path / "tools.db")
    registry = ToolRegistry(auto_register=False, learned_dir=tmp_path / "learned" / "tools")
    for raw in ({"name": "send_message"}, {"name": "search", "annotations": {"readOnlyHint": True}}):
        registry.register(McpTool("gmail", AsyncMock(spec=McpClient), McpToolDefinition.model_validate(raw), readings))

    with bind_services(ApiServices(tool_registry=registry, north_home=tmp_path)):
        before = {row["name"]: row for row in await web_api.list_tools()}
        corrected = await web_api.correct_tool_reading(
            "mcp__gmail__send_message", web_api.ToolReadingUpdate(sends=False, spends=True)
        )
        after = {row["name"]: row for row in await web_api.list_tools()}
        with pytest.raises(HTTPException) as only_reads:
            await web_api.correct_tool_reading(
                "mcp__gmail__search", web_api.ToolReadingUpdate(sends=True, spends=False)
            )
        with pytest.raises(HTTPException) as unknown:
            await web_api.correct_tool_reading("no_such_tool", web_api.ToolReadingUpdate(sends=True, spends=False))

    assert before["mcp__gmail__send_message"]["reading"]["sends"] is True, "not read yet: it counts as a send"
    assert before["mcp__gmail__send_message"]["reading"]["by"] == ""
    assert before["mcp__gmail__search"]["reading"] is None, "a tool that only reads has nothing to state"
    assert corrected == after["mcp__gmail__send_message"]["reading"]
    assert (corrected["sends"], corrected["spends"], corrected["by"]) == (False, True, "you")
    assert only_reads.value.status_code == 422 and unknown.value.status_code == 404


async def test_dashboard_tool_edits_stay_candidates_until_runtime_activation(tmp_path) -> None:
    learned = tmp_path / "learned" / "tools"
    registry = ToolRegistry(learned_dir=learned)

    with bind_services(ApiServices(tool_registry=registry, north_home=tmp_path)):
        created = await web_api.create_tool(
            web_api.ToolCreate(
                name="job_lookup",
                description="Look up one job listing.",
                tool_type="specialized",
            )
        )
        detail = await web_api.get_tool("job_lookup")
        listed = await web_api.list_tools()

    candidate = learned / "candidates" / "specialized" / "job_lookup.py"
    active = learned / "specialized" / "job_lookup.py"
    assert created["status"] == "candidate"
    assert detail["status"] == "candidate"
    assert next(row for row in listed if row["name"] == "job_lookup")["status"] == "candidate"
    assert candidate.exists()
    assert not active.exists()
    assert "job_lookup" not in registry.all_tool_names()


async def test_dashboard_edit_of_builtin_tool_creates_candidate_override(tmp_path) -> None:
    learned = tmp_path / "learned" / "tools"
    registry = ToolRegistry(auto_register=True, learned_dir=learned)
    original = registry.get("fetch_url")
    content = _read_tool("fetch_url", learned).data["content"]

    with bind_services(ApiServices(tool_registry=registry, north_home=tmp_path)):
        result = await web_api.update_tool("fetch_url", web_api.ToolUpdate(content=content))

    assert result["status"] == "candidate"
    assert learned.joinpath("candidates", "universal", "fetch_url.py").exists()
    assert registry.get("fetch_url") is original


async def test_each_list_says_when_your_own_thing_last_changed_and_not_for_what_north_ships(tmp_path) -> None:
    """The list pages share an Updated column. A shipped file's date says only when north was installed."""
    learned = tmp_path / "learned" / "tools"
    registry = ToolRegistry(learned_dir=learned)
    with bind_services(ApiServices(tool_registry=registry, north_home=tmp_path)):
        await web_api.create_tool(
            web_api.ToolCreate(name="job_lookup", description="Look up one job listing.", tool_type="specialized")
        )
        listed = {row["name"]: row for row in await web_api.list_tools()}

    assert isinstance(listed["job_lookup"]["updated_at"], float)
    shipped = [row for row in listed.values() if row["source"] == "built-in"]
    assert shipped and all(row["updated_at"] is None for row in shipped)
