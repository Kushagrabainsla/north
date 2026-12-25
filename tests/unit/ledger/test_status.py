"""One status for a run, whoever reads it (issue #181, step 5.1).

The table in web/src/pages/taskStatus.table.json holds row sequences, newest first, and the status
each one means. It is run here against `status_of` and the readers that call it, and in
web/src/pages/Tasks.test.ts against the Tasks page, which works from the rows it already holds.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from approval.interaction import UserInteraction
from approval.store import ApprovalStore
from ledger import LIFECYCLE_ACTIONS, TASK_ENDINGS, LedgerEntry, LedgerSource, TaskStatus, status_of
from orchestrator.orchestrator import Orchestrator
from tools.models import ToolInput
from tools.universal.get_task_status import GetTaskStatusTool

_TABLE = json.loads(
    (Path(__file__).parents[3] / "web" / "src" / "pages" / "taskStatus.table.json").read_text(encoding="utf-8")
)
_CASES = [pytest.param(case["actions"], case["status"], id=case["name"]) for case in _TABLE]


def _rows(actions: list[str]) -> list[LedgerEntry]:
    """Ledger rows for *actions*, newest first, as a query returns them."""
    now = datetime.now(UTC)
    return [
        LedgerEntry(
            id=f"e{index}", timestamp=now - timedelta(seconds=index), source=LedgerSource.SYSTEM, task_id="t1", action=a
        )
        for index, a in enumerate(actions)
    ]


@pytest.mark.parametrize(("actions", "expected"), _CASES)
def test_status_of_reads_the_latest_lifecycle_row(actions: list[str], expected: str) -> None:
    assert status_of(_rows(actions)) is TaskStatus(expected)


@pytest.mark.parametrize(("actions", "expected"), [case for case in _CASES if case.values[0]])
async def test_get_task_and_the_status_tool_agree_with_it(actions: list[str], expected: str) -> None:
    rows = _rows(actions)
    ledger = MagicMock()
    ledger.query_summaries = AsyncMock(return_value=rows)
    ledger.query = AsyncMock(return_value=rows)
    stream = MagicMock()
    approval_store = ApprovalStore()
    orchestrator = Orchestrator(
        ledger=ledger,
        agent=MagicMock(),
        north_star_checker=MagicMock(),
        failure_handler=MagicMock(),
        interaction=UserInteraction(approval_store, notifier=MagicMock(), stream_manager=stream),
        stream_manager=stream,
        approval_store=approval_store,
    )

    task = await orchestrator.get_task("t1")
    told = await GetTaskStatusTool(ledger=ledger).run(ToolInput(params={"task_id": "t1"}))

    assert task is not None and task.status == expected
    assert told.data["status"] == expected


def test_every_ending_and_every_status_is_in_the_table() -> None:
    """A new lifecycle action or status without a row here is one no reader was checked against."""
    in_table = {action for case in _TABLE for action in case["actions"]}

    assert in_table >= LIFECYCLE_ACTIONS
    assert {TaskStatus(value) for value in TASK_ENDINGS.values()} <= {TaskStatus(case["status"]) for case in _TABLE}


def test_a_status_is_working_stopped_or_ended_and_only_one_of_them() -> None:
    for status in TaskStatus:
        assert [status.is_working, status.is_stopped, status.has_ended].count(True) == 1
