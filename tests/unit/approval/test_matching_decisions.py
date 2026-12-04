"""Your earlier decisions are selected by match with the request, not by age (issue #133).

North gave the memory decider your 5 newest answers and your 10 newest decisions on the
agent's cards, and compared nothing. An answer was gone from the list after five newer
ones, so a flow asked the same question again.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from approval.approval_memory import ApprovalMemory
from approval.decider import MemoryDecider
from approval.models import ApprovalDecision, Card, CardType
from inference.models import CompletionRequest, CompletionResponse
from memory import ContextDocument, MemoryContext, MemoryPrincipal
from tests.conftest import MockInferenceRouter

_SIZE = 256


class _Embedder:
    """A stand-in embedding model: one count for each word, so texts that share words are close."""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.fails = False

    async def __call__(self, texts: list[str]) -> list[list[float]]:
        if self.fails:
            raise RuntimeError("no embedding model")
        self.texts += texts
        return [self._vector(text) for text in texts]

    @staticmethod
    def _vector(text: str) -> list[float]:
        vector = [0.0] * _SIZE
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            vector[sum(word.encode()) % _SIZE] += 1.0
        return vector


def _answer(memory: ApprovalMemory, question: str, answer: str, *, agent: str = "north", task_id: str = "") -> None:
    card = Card.new(type=CardType.QUESTION, agent=agent, title="North - Question", message=question, task_id=task_id)
    memory.record(agent, "", ApprovalDecision.ANSWERED, card=card, chosen_option=answer)


def _other_answers(memory: ApprovalMemory, count: int) -> None:
    for n in range(count):
        _answer(memory, f"Send invitation number {n} to the people on the list?", "Send it")


async def test_an_answer_is_found_by_match_after_many_newer_answers(tmp_path: Path) -> None:
    memory = ApprovalMemory(tmp_path / "m.db", embed_fn=_Embedder())
    _answer(memory, "Which research topics do you want in the briefing?", "Distributed systems and world models")
    _other_answers(memory, 8)

    newest = [row["chosen_option"] for row in memory.answers(5)]
    found = await memory.matching("north Which research topics for the briefing?", "north", approvals=10, answers=5)

    assert "Distributed systems and world models" not in newest  # the old list lost it
    assert found[0]["chosen_option"] == "Distributed systems and world models"


async def test_without_an_embedding_model_shared_words_rank(tmp_path: Path) -> None:
    memory = ApprovalMemory(tmp_path / "m.db")
    _answer(memory, "Which research topics do you want in the briefing?", "Distributed systems")
    _other_answers(memory, 8)

    found = await memory.matching("Which research topics for the briefing?", "north", approvals=10, answers=5)

    assert found[0]["chosen_option"] == "Distributed systems"


async def test_a_failed_embedding_call_falls_back_to_shared_words(tmp_path: Path) -> None:
    embedder = _Embedder()
    embedder.fails = True
    memory = ApprovalMemory(tmp_path / "m.db", embed_fn=embedder)
    _answer(memory, "Which research topics do you want in the briefing?", "Distributed systems")
    _other_answers(memory, 8)

    found = await memory.matching("Which research topics for the briefing?", "north", approvals=10, answers=5)

    assert found[0]["chosen_option"] == "Distributed systems"


async def test_approvals_are_the_agents_own_and_answers_come_from_any_agent(tmp_path: Path) -> None:
    memory = ApprovalMemory(tmp_path / "m.db", embed_fn=_Embedder())
    memory.record("bash", "bash shell_command cmd=npm run build", "approved")
    memory.record("git", "git git op=push", "approved")
    _answer(memory, "Push the release branch?", "Yes, push it", agent="coder")

    found = await memory.matching("git push the branch", "bash", approvals=10, answers=5)

    texts = [str(row["text"]) for row in found]
    assert any("npm run build" in text for text in texts)
    assert not any("op=push" in text for text in texts), "a yes to git's action says nothing about bash's"
    assert any("Push the release branch?" in text for text in texts)


async def test_each_kind_has_its_own_limit(tmp_path: Path) -> None:
    """The many approvals of one action each day must not push the batch answer out of the list."""
    memory = ApprovalMemory(tmp_path / "m.db", embed_fn=_Embedder())
    for n in range(12):
        memory.record("browser", f"browser click connect on profile {n}", "approved")
    _answer(memory, "Send these connection requests to the people on the list?", "Approve all")

    found = await memory.matching("browser click connect on profile 99", "browser", approvals=3, answers=2)

    assert [row["decision"] for row in found] == ["approved"] * 3 + [ApprovalDecision.ANSWERED]


async def test_the_same_text_is_ranked_once_by_its_latest_decision(tmp_path: Path) -> None:
    memory = ApprovalMemory(tmp_path / "m.db", embed_fn=_Embedder())
    for _ in range(3):
        _answer(memory, "Which research topics do you want?", "World models")
    _answer(memory, "Which research topics do you want?", "Agent harnesses")

    found = await memory.matching("research topics", "north", approvals=10, answers=5)

    # One row for each answer you gave to the question; of two equal matches, the later is first.
    assert [row["chosen_option"] for row in found] == ["Agent harnesses", "World models"]


async def test_a_text_is_embedded_once_and_its_vector_is_kept(tmp_path: Path) -> None:
    embedder = _Embedder()
    memory = ApprovalMemory(tmp_path / "m.db", embed_fn=embedder)
    _answer(memory, "Which research topics do you want?", "World models")

    await memory.matching("research topics", "north", approvals=10, answers=5)
    await ApprovalMemory(tmp_path / "m.db", embed_fn=embedder).matching("topics", "north", approvals=10, answers=5)

    stored = [text for text in embedder.texts if "Which research topics do you want?" in text]
    assert len(stored) == 1
    assert embedder.texts.count("research topics") == 1 and embedder.texts.count("topics") == 1


async def test_a_change_of_embedding_model_clears_the_vectors(tmp_path: Path) -> None:
    embedder = _Embedder()
    memory = ApprovalMemory(tmp_path / "m.db", embed_fn=embedder, embedding_model="model-a")
    _answer(memory, "Which research topics do you want?", "World models")
    await memory.matching("research topics", "north", approvals=10, answers=5)

    changed = ApprovalMemory(tmp_path / "m.db", embed_fn=embedder, embedding_model="model-b")
    with sqlite3.connect(tmp_path / "m.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM decision_vectors").fetchone()[0] == 0
    found = await changed.matching("research topics", "north", approvals=10, answers=5)

    assert found[0]["chosen_option"] == "World models"  # embedded again, and the answer is kept


async def test_an_answer_stored_without_its_question_is_not_compared(tmp_path: Path) -> None:
    """On the live install, 8 old answers held only "General - Question" and matched every question."""
    memory = ApprovalMemory(tmp_path / "m.db", embed_fn=_Embedder())
    _answer(memory, "Which browser do you want?", "The existing Chrome")
    with sqlite3.connect(tmp_path / "m.db") as conn:  # as stored before the whole card was kept
        conn.execute("UPDATE decisions SET summary = ''")
    _answer(memory, "Which research topics do you want?", "World models")

    found = await memory.matching("North - Question Which browser?", "north", approvals=10, answers=5)

    assert [row["chosen_option"] for row in found] == ["World models"]


async def test_no_decisions_match_nothing(tmp_path: Path) -> None:
    memory = ApprovalMemory(tmp_path / "m.db", embed_fn=_Embedder())

    assert await memory.matching("anything", "north", approvals=10, answers=5) == []


def test_a_decision_is_stored_with_the_flow_that_asked(tmp_path: Path) -> None:
    flows = {"job-1": "daily-research-briefing"}
    memory = ApprovalMemory(tmp_path / "m.db", flow_of=lambda task_id: flows.get(task_id, ""))

    _answer(memory, "Which topics?", "World models", task_id="job-1")
    _answer(memory, "Which database?", "Postgres", task_id="chat-task")

    assert [row["flow"] for row in memory.answers(5)] == ["", "daily-research-briefing"]


def test_a_flow_lookup_that_fails_does_not_lose_the_decision(tmp_path: Path) -> None:
    def broken(task_id: str) -> str:
        raise RuntimeError("the flow store is locked")

    memory = ApprovalMemory(tmp_path / "m.db", flow_of=broken)

    _answer(memory, "Which topics?", "World models", task_id="job-1")

    assert memory.answers(5)[0]["chosen_option"] == "World models"


def test_a_table_from_before_the_flow_column_gets_it(tmp_path: Path) -> None:
    db = tmp_path / "m.db"
    ApprovalMemory(db).record("bash", "bash shell_command cmd=pytest", "approved")
    with sqlite3.connect(db) as conn:  # as an install from before issue #133
        conn.execute("ALTER TABLE decisions DROP COLUMN flow")

    reopened = ApprovalMemory(db)

    reopened.record("bash", "bash shell_command cmd=ruff", "approved")
    assert reopened.recall("bash", "bash shell_command cmd=pytest") == "approved"
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM decisions WHERE flow = ''").fetchone()[0] == 2


# ── What the memory decider reads ────────────────────────────────────────────


class _Memory:
    async def principal_for(self, name: str, domain: str | None = None, workspace: str = "") -> MemoryPrincipal:
        return MemoryPrincipal(name=name, domain=domain, allowed_domains=frozenset())

    async def recall(self, principal, query, *, fact_limit=15, episode_limit=3) -> MemoryContext:
        return MemoryContext()

    async def read_document(self, doc: ContextDocument) -> str:
        return ""


class _Model(MockInferenceRouter):
    def __init__(self, reply: dict) -> None:
        self.reply = reply
        self.requests: list[CompletionRequest] = []

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        self.requests.append(request)
        return CompletionResponse(text=json.dumps(self.reply), model_used="m", tokens_in=1, tokens_out=1, cost_usd=0.0)


async def test_the_decider_reads_an_old_answer_that_matches_with_its_day_and_its_flow(tmp_path: Path) -> None:
    flows = {"job-1": "daily-research-briefing"}
    past = ApprovalMemory(tmp_path / "m.db", embed_fn=_Embedder(), flow_of=lambda task_id: flows.get(task_id, ""))
    _answer(past, "Which research topics do you want in the briefing?", "World models", task_id="job-1")
    with sqlite3.connect(tmp_path / "m.db") as conn:
        conn.execute("UPDATE decisions SET decided_at = '2026-11-20T18:00:00+00:00'")
    _other_answers(past, 8)
    model = _Model({"decision": "answer", "option": "World models", "reason": "you said so", "used": ["D1"]})
    decider = MemoryDecider(_Memory(), model, past)
    today = Card.new(
        type=CardType.QUESTION,
        agent="north",
        title="North - Question",
        message="Which research topics do you want in the briefing?",
    )

    answer = await decider.answer(today)

    prompt = model.requests[0].prompt
    assert "and you answered 'World models', on 2026-11-20 in the flow 'daily-research-briefing'" in prompt
    assert "Send invitation number 7" in prompt, "your latest answers are still read"
    assert "When two of them disagree, the later one counts." in prompt
    assert answer.chosen_option == "World models"
    assert "in the flow 'daily-research-briefing'" in answer.memory_used[0].text
