"""Unit tests for task queueing and model-recovery auto-drain."""

from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock

import pytest

from approval.interaction import UserInteraction
from approval.store import ApprovalStore
from inference.exceptions import AllModelsRateLimitedError, ModelRateLimitedError, ProviderUnavailableError
from ledger import LedgerEntry, LedgerSource, LedgerStatus
from orchestrator.models import TaskRequest
from orchestrator.orchestrator import Orchestrator
from orchestrator.running_tasks import RunningTaskStore
from tests.conftest import wait_until


@pytest.fixture
def running_task_store(tmp_path) -> RunningTaskStore:
    return RunningTaskStore(tmp_path / "running_tasks.db")


def _orch(running_task_store: RunningTaskStore | None = None):
    stream = MagicMock()
    stream.emit = AsyncMock()
    stream.emit_done = AsyncMock()
    ledger = MagicMock()
    ledger.write = AsyncMock()
    ledger.query = AsyncMock(return_value=[])
    ledger.query_summaries = AsyncMock(return_value=[])
    approval_store_ = ApprovalStore()
    return Orchestrator(
        ledger=ledger,
        agent=type("A", (), {"name": "north"})(),
        north_star_checker=MagicMock(),
        failure_handler=MagicMock(),
        interaction=UserInteraction(approval_store_, notifier=MagicMock(), stream_manager=stream),
        stream_manager=stream,
        approval_store=approval_store_,
        running_task_store=running_task_store,
    )


def _record_writes(orch):
    writes: list[LedgerEntry] = []

    async def rec(entry):
        writes.append(entry)

    orch._journal.write = rec
    return writes


def _emitted_events(orch):
    return [c.args[1] for c in orch._stream_manager.emit.call_args_list]


# ------------------------------------------------ RunningTaskStore Queue Tests


async def test_running_task_store_queue_lifecycle(running_task_store: RunningTaskStore) -> None:
    req = TaskRequest(prompt="test queue", source=LedgerSource.PROMPT)
    await running_task_store.mark_running("t1", req, attempt=0)

    # Initial state
    all_tasks = await running_task_store.list_all()
    assert len(all_tasks) == 1
    assert all_tasks[0].status == "running"

    # Transition to queued
    queued_ok = await running_task_store.mark_queued("t1", attempt=1)
    assert queued_ok is True

    queued = await running_task_store.list_queued()
    assert len(queued) == 1
    assert queued[0].task_id == "t1"
    assert queued[0].attempt == 1
    assert queued[0].status == "queued"

    # Claimed again: its recovery attempt is running
    resumed_ok = await running_task_store.mark_retrying_from_queued("t1")
    assert resumed_ok is True

    queued_after = await running_task_store.list_queued()
    assert len(queued_after) == 0

    running_after = await running_task_store.list_all()
    assert len(running_after) == 1
    assert running_after[0].status == "retrying"


# ------------------------------------------------ Orchestrator Queueing on Model Scarcity


@pytest.mark.asyncio
async def test_model_scarcity_queues_task(running_task_store: RunningTaskStore) -> None:
    orch = _orch(running_task_store)
    writes = _record_writes(orch)

    req = TaskRequest(prompt="write code", source=LedgerSource.PROMPT)
    await running_task_store.mark_running("t1", req, attempt=0)

    # North's run raises AllModelsRateLimitedError
    orch._run_north = AsyncMock(side_effect=AllModelsRateLimitedError("No models available"))

    await orch._process_task("t1", req)

    # Verify task was queued
    queued = await running_task_store.list_queued()
    assert len(queued) == 1
    assert queued[0].task_id == "t1"
    assert queued[0].attempt == 1

    # Verify ledger and events
    assert writes[-1].action == "task_queued"
    assert writes[-1].status == LedgerStatus.PENDING
    assert "task_queued" in _emitted_events(orch)
    # Enqueueing does not bypass backoff; only an actual pool-recovery signal does.
    assert not orch._queue_wake_event.is_set()


@pytest.mark.asyncio
async def test_north_failing_for_want_of_a_model_queues_the_task(running_task_store: RunningTaskStore) -> None:
    orch = _orch(running_task_store)
    writes = _record_writes(orch)
    req = TaskRequest(prompt="research it", source=LedgerSource.PROMPT)
    await running_task_store.mark_running("t1", req)

    from orchestrator.model_scarcity import AgentFailure

    await orch._finish_task("t1", failure=AgentFailure("no model", "model_unavailable", waits_for="a model"))

    assert (await running_task_store.get("t1")).status == "queued"
    assert writes[-1].action == "task_queued"
    assert all(entry.action != "task_completed" for entry in writes)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        ModelRateLimitedError("claude", "anthropic"),
        ProviderUnavailableError("502 from the provider"),
        ConnectionError("network is unreachable"),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_north_failing_for_any_missing_resource_queues_the_task(
    running_task_store: RunningTaskStore, error: Exception
) -> None:
    """Issue #131: these failed the task after 3 tries, while the same error before north's run queued it."""
    orch = _orch(running_task_store)
    _record_writes(orch)
    orch._heartbeat = AsyncMock()
    req = TaskRequest(prompt="research it", source=LedgerSource.PROMPT)
    await running_task_store.mark_running("t1", req)
    orch._run_agent_with_retry = AsyncMock(side_effect=error)

    await orch._run_north("t1", "research it", "/tmp", "", None)

    assert (await running_task_store.get("t1")).status == "queued"
    assert "task_failed" not in _emitted_events(orch)


@pytest.mark.asyncio
async def test_a_task_that_acted_waits_too_when_its_run_stopped_at_a_step(
    running_task_store: RunningTaskStore,
) -> None:
    """Its run is paused and continues at that step, so nothing is done again."""
    orch = _orch(running_task_store)
    _record_writes(orch)
    req = TaskRequest(prompt="send it", source=LedgerSource.PROMPT)
    await running_task_store.mark_running("t1", req)
    await running_task_store.mark_side_effect("t1")

    from orchestrator.model_scarcity import AgentFailure

    await orch._finish_task("t1", failure=AgentFailure("no model", "model_unavailable", waits_for="a model"))

    assert (await running_task_store.get("t1")).status == "queued"


@pytest.mark.asyncio
async def test_a_task_waiting_for_a_model_never_runs_out_of_attempts(running_task_store: RunningTaskStore) -> None:
    """#34: a missing model freezes a task; it does not fail it after N tries."""
    orch = _orch(running_task_store)
    writes = _record_writes(orch)

    req = TaskRequest(prompt="write code", source=LedgerSource.PROMPT)
    await running_task_store.mark_running("t1", req, attempt=50)

    orch._run_north = AsyncMock(side_effect=AllModelsRateLimitedError("No models available"))

    await orch._process_task("t1", req)

    assert (await running_task_store.get("t1")).status == "queued"
    assert writes[-1].action == "task_queued"


@pytest.mark.asyncio
async def test_a_task_waiting_for_the_network_is_queued_too(running_task_store: RunningTaskStore) -> None:
    orch = _orch(running_task_store)
    req = TaskRequest(prompt="write code", source=LedgerSource.PROMPT)
    await running_task_store.mark_running("t1", req)

    orch._run_north = AsyncMock(side_effect=ConnectionError("network is unreachable"))

    await orch._process_task("t1", req)

    assert (await running_task_store.get("t1")).status == "queued"


@pytest.mark.asyncio
async def test_cancel_queued_task(running_task_store: RunningTaskStore) -> None:
    orch = _orch(running_task_store)
    writes = _record_writes(orch)

    req = TaskRequest(prompt="write code", source=LedgerSource.PROMPT)
    await running_task_store.mark_running("t1", req)
    await running_task_store.mark_queued("t1", attempt=1)

    cancelled = await orch.cancel_task("t1")
    assert cancelled is True

    # Should be cleared
    queued = await running_task_store.list_queued()
    assert len(queued) == 0

    assert writes[-1].action == "task_cancelled"
    assert "task_cancelled" in _emitted_events(orch)


@pytest.mark.asyncio
async def test_get_task_reports_queued_status(running_task_store: RunningTaskStore) -> None:
    orch = _orch(running_task_store)
    req = TaskRequest(prompt="write code", source=LedgerSource.PROMPT)
    await running_task_store.mark_running("t1", req)
    await running_task_store.mark_queued("t1", attempt=1)

    entry = LedgerEntry.new(
        source=LedgerSource.SYSTEM,
        task_id="t1",
        action="task_queued",
        status=LedgerStatus.PENDING,
    )
    orch._ledger.query_summaries = AsyncMock(return_value=[entry])

    resp = await orch.get_task("t1")
    assert resp is not None
    assert resp.status == "queued"


@pytest.mark.asyncio
async def test_get_task_reports_retrying_status(running_task_store: RunningTaskStore) -> None:
    orch = _orch(running_task_store)
    req = TaskRequest(prompt="write code", source=LedgerSource.PROMPT)
    await running_task_store.mark_running("t1", req)
    await running_task_store.mark_queued("t1", attempt=1)
    await running_task_store.mark_retrying_from_queued("t1")
    entry = LedgerEntry.new(
        source=LedgerSource.SYSTEM,
        task_id="t1",
        action="task_retrying",
        status=LedgerStatus.PENDING,
    )
    orch._ledger.query_summaries = AsyncMock(return_value=[entry])

    resp = await orch.get_task("t1")

    assert resp is not None
    assert resp.status == "retrying"


@pytest.mark.asyncio
async def test_drain_queued_tasks_loop_resumes_task(running_task_store: RunningTaskStore) -> None:
    orch = _orch(running_task_store)
    writes = _record_writes(orch)

    req = TaskRequest(prompt="write code", source=LedgerSource.PROMPT)
    await running_task_store.mark_running("t1", req)
    await running_task_store.mark_queued("t1", attempt=1)

    processed_tasks = []

    async def mock_process(task_id, req):
        processed_tasks.append(task_id)

    orch._process_task = mock_process

    # Run the drainer until it hands the task on. Its store reads and writes run in a thread, so a
    # fixed 50 ms was not always enough on a slow machine.
    drain_task = asyncio.create_task(orch.drain_queued_tasks_loop(poll_interval=0.01))
    orch.notify_model_recovery()

    await wait_until(lambda: "t1" in processed_tasks, what="the drainer resumed t1", task=drain_task)
    drain_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await drain_task

    assert "t1" in processed_tasks
    queued = await running_task_store.list_queued()
    assert len(queued) == 0
    assert writes[-1].action == "task_retrying"
