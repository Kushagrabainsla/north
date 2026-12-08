"""ask_user goes through the approval layer in every mode; in autonomous the memory decider answers.

The agent used to read the mode itself and, in autonomous, tell the model to
guess. Now it always asks through the one card channel, and the mode decides who
answers (#29).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from agents.agentic_llm_agent import AgenticLLMAgent
from agents.models import AgentConfig, AgentDependencies, AgentPayload
from agents.north.agent import NorthAgent
from agents.schemas import ASK_USER_SCHEMA
from approval.interaction import UserInteraction
from approval.models import ApprovalDecision
from approval.store import ApprovalStore
from config.approval_mode import ApprovalMode
from memory import SQLiteContextStore
from tests.conftest import MockInferenceRouter, StubDecider, approval_policy, deciding
from tools.confidence import ConfidenceTracker
from tools.registry import ToolRegistry
from utils.db import open_db_connection

AGENTS_DIR = Path(__file__).parent.parent.parent.parent / "agents"


def _agent(tmp_path: Path, mode: ApprovalMode, decider: StubDecider, store: ApprovalStore) -> AgenticLLMAgent:
    policy = approval_policy(mode, decider=decider)
    deps = AgentDependencies(
        context_store=SQLiteContextStore(tmp_path / "memory.db"),
        inference_router=MockInferenceRouter(),
        tool_registry=ToolRegistry(auto_register=False),
        confidence_tracker=ConfidenceTracker(db_path=tmp_path / "tools.db"),
        interaction=UserInteraction(store, policy=policy),
    )
    config = AgentConfig.from_yaml(AGENTS_DIR / "north" / "config.yaml")
    return NorthAgent(config, deps)


def _ask(agent: AgenticLLMAgent, question: str = "Which DB?", options=("Postgres", "SQLite")):
    return agent._ask_user(AgentPayload(task_id="t1", prompt="p"), {"question": question, "options": list(options)})


@pytest.mark.asyncio
async def test_autonomous_answers_from_memory_and_keeps_the_reason(tmp_path: Path) -> None:
    store = ApprovalStore()
    decider = deciding(ApprovalDecision.ANSWERED, "Postgres", "you use Postgres everywhere", ("uses Postgres",))
    agent = _agent(tmp_path, ApprovalMode.AUTONOMOUS, decider, store)

    out = json.loads(await _ask(agent))

    assert out == {
        "success": True,
        "answered": True,
        "answer": "Postgres",
        "answered_by": (
            "north's memory decider, for the user, in the approval mode the user chose, so it is the user's answer"
        ),
    }
    [card] = store.all()
    assert card.reason == "you use Postgres everywhere"
    assert card.decided_by == "memory_decider"
    assert [ref.text for ref in card.memory_used] == ["uses Postgres"]
    assert not store.pending()


@pytest.mark.asyncio
async def test_autonomous_waits_for_you_when_the_decider_cannot_decide(tmp_path: Path) -> None:
    store = ApprovalStore()
    agent = _agent(tmp_path, ApprovalMode.AUTONOMOUS, StubDecider(None), store)

    asking = asyncio.create_task(_ask(agent))
    await asyncio.sleep(0)
    [card] = store.pending()
    store.resolve(card.id, ApprovalDecision.ANSWERED, chosen_option="SQLite")

    assert json.loads(await asking)["answer"] == "SQLite"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [ApprovalMode.ASK, ApprovalMode.SAFE])
async def test_ask_and_safe_never_let_the_decider_answer(tmp_path: Path, mode: ApprovalMode) -> None:
    store = ApprovalStore()
    decider = deciding(ApprovalDecision.ANSWERED, "Postgres")
    agent = _agent(tmp_path, mode, decider, store)

    asking = asyncio.create_task(_ask(agent))
    await asyncio.sleep(0)
    assert len(store.pending()) == 1
    assert not decider.asked
    asking.cancel()


@pytest.mark.asyncio
async def test_ask_user_requires_a_question(tmp_path: Path) -> None:
    agent = _agent(tmp_path, ApprovalMode.AUTONOMOUS, StubDecider(None), ApprovalStore())
    out = json.loads(await _ask(agent, question="  "))
    assert out["success"] is False


def test_ask_user_schema_supports_a_real_user_action() -> None:
    properties = ASK_USER_SCHEMA["function"]["parameters"]["properties"]
    assert properties["requires_user_action"]["type"] == "boolean"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [ApprovalMode.ASK, ApprovalMode.SAFE])
async def test_login_handoff_waits_when_central_mode_requires_person(tmp_path: Path, mode: ApprovalMode) -> None:
    store = ApprovalStore(tmp_path / "approvals.db")
    decider = deciding(ApprovalDecision.ANSWERED, "Done")
    agent = _agent(tmp_path, mode, decider, store)
    asking = asyncio.create_task(
        agent._ask_user(
            AgentPayload(task_id="login-task", prompt="Draft an application"),
            {
                "question": "Complete sign-in in your University profile, then choose Done.",
                "options": ["Done"],
                "requires_user_action": True,
            },
        )
    )
    try:
        await asyncio.sleep(0)
        assert not asking.done(), "The AI cannot complete a physical login on the user's behalf."
        assert not decider.asked
        [card] = store.pending()
        assert card.task_id == "login-task"
        assert card.requires_user_action
        assert store.tasks_waiting_on_you() == {"login-task"}
        with open_db_connection(tmp_path / "approvals.db") as conn:
            assert conn.execute("SELECT status FROM approval_cards WHERE id = ?", (card.id,)).fetchone()[0] == "pending"

        store.resolve(card.id, ApprovalDecision.ANSWERED, chosen_option="Done")
        answer = json.loads(await asyncio.wait_for(asking, timeout=1))
        assert answer == {"success": True, "answered": True, "answer": "Done", "answered_by": "the user"}
        assert not store.tasks_waiting_on_you()
    finally:
        if not asking.done():
            asking.cancel()
        await asyncio.gather(asking, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [ApprovalMode.AUTONOMOUS, ApprovalMode.YOLO])
async def test_login_handoff_uses_the_same_mode_policy_as_other_questions(tmp_path: Path, mode: ApprovalMode) -> None:
    store = ApprovalStore()
    decider = deciding(ApprovalDecision.ANSWERED, "Done")
    agent = _agent(tmp_path, mode, decider, store)
    out = json.loads(
        await agent._ask_user(
            AgentPayload(task_id="t1", prompt="p"),
            {"question": "Continue after login?", "options": ["Done"], "requires_user_action": True},
        )
    )
    assert out["success"]
    [card] = store.all()
    assert card.requires_user_action
    assert card.decided_by == ("memory_decider" if mode is ApprovalMode.AUTONOMOUS else "yolo")
    assert not store.pending()


@pytest.mark.asyncio
async def test_user_action_flag_rejects_non_boolean_values(tmp_path: Path) -> None:
    store = ApprovalStore()
    decider = deciding(ApprovalDecision.ANSWERED, "Done")
    agent = _agent(tmp_path, ApprovalMode.AUTONOMOUS, decider, store)
    answer = json.loads(
        await agent._ask_user(
            AgentPayload(task_id="t1", prompt="p"),
            {"question": "Finish login?", "requires_user_action": "true"},
        )
    )
    assert not answer["success"]
    assert not decider.asked
    assert not store.all()
