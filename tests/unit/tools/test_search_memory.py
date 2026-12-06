"""search_memory finds what the core card leaves out, by the same search recall uses, and only reads."""

from __future__ import annotations

from pathlib import Path

import pytest

from agents.base import _ESSENTIAL_TOOL_NAMES
from config.approval_mode import ApprovalMode
from memory import LocalMemoryGateway, SQLiteContextStore
from memory.episodic import EpisodicStore
from memory.facts import FactStore
from tests.conftest import bind_approvals, rejecting_store
from tools.models import ToolInput
from tools.universal.search_memory import SearchMemoryTool


async def _no_vectors(texts: list[str]) -> list[list[float]]:
    return [[] for _ in texts]


@pytest.fixture
async def tool(tmp_path: Path) -> SearchMemoryTool:
    gateway = LocalMemoryGateway(
        SQLiteContextStore(tmp_path / "memory.db"),
        FactStore(db_path=tmp_path / "facts.db", embed_fn=_no_vectors),
        EpisodicStore(db_path=tmp_path / "episodic.db"),
    )
    await gateway.add_fact("Sam studies at State University", "education")
    await gateway.record_note("t1", "general", "Asked: fix the thesis build. Did: pinned the LaTeX version.")
    # Asked in the strictest mode with a card that is always refused: a read must raise no card.
    return bind_approvals(SearchMemoryTool(gateway), mode=ApprovalMode.ASK, store=rejecting_store())


async def test_it_returns_matching_facts_and_notes(tool) -> None:
    out = await tool.execute(ToolInput(params={"query": "thesis university", "limit": 4}))

    assert out.success, out.error
    assert any("State University" in fact for fact in out.data["facts"])
    assert any("LaTeX" in note for note in out.data["notes"])
    text = tool.format_output(out.data)
    assert text.startswith("Facts:\n- ") and "Notes from past tasks:\n- " in text


async def test_it_says_when_nothing_matches(tool) -> None:
    out = await tool.execute(ToolInput(params={"query": "zebra"}))

    assert out.success
    assert tool.format_output(out.data) == "Nothing in memory matches 'zebra'. Try other words."


async def test_it_only_reads_and_asks_no_one(tool) -> None:
    _, error, request = await tool.prepare(ToolInput(params={"query": "thesis"}))

    assert tool.is_mutating is False
    assert error == "" and request is None


def test_every_task_starts_with_it() -> None:
    assert "search_memory" in _ESSENTIAL_TOOL_NAMES
