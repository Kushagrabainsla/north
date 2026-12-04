"""Issue #131 from end to end: the approval model's account has no credit, and then it has.

On one install this put 36 cards to the user in 6 days. Here the real policy, decider and router run
against a provider that answers each request with Anthropic's 400 for "no credit".
"""

from __future__ import annotations

import asyncio
import json

from approval.decider import MemoryDecider
from approval.interaction import UserInteraction
from approval.model_wait import ModelWait
from approval.models import ApprovalDecision, Card, CardType
from approval.notices import NoticeStore
from approval.policy import ApprovalPolicy
from approval.store import ApprovalStore
from approval.unattended import UnattendedPolicy
from config.approval_mode import ApprovalMode
from inference.dispatcher import ModelDispatcher
from inference.exceptions import RequestRejectedError
from inference.facts.models import Endpoint, ModelFacts
from inference.models import CompletionResponse
from memory import ContextDocument, MemoryContext, MemoryPrincipal
from orchestrator.provider_messages import ProviderMessages
from tests.conftest import wait_until


class Account:
    """The provider `acme`, whose account has no credit until `funded` is set."""

    name = "acme"

    def __init__(self) -> None:
        self.funded = False

    def get_models(self) -> dict:
        return {}

    async def complete(self, model_id: str, request) -> CompletionResponse:
        if not self.funded:
            body = {"type": "error", "error": {"message": "Your credit balance is too low."}}
            raise RequestRejectedError("acme returned 400", status_code=400, body=body)
        text = json.dumps({"decision": "approve", "reason": "you deploy on Tuesdays", "used": ["F1"]})
        return CompletionResponse(text=text, model_used=model_id, tokens_in=1, tokens_out=1, cost_usd=0.0)


class Memory:
    async def principal_for(self, name: str, domain: str | None = None, workspace: str = "") -> MemoryPrincipal:
        return MemoryPrincipal(name=name, domain=domain, allowed_domains=frozenset())

    async def recall(self, principal, query, *, fact_limit=15, episode_limit=3) -> MemoryContext:
        return MemoryContext(facts=["You deploy on Tuesdays"])

    async def read_document(self, doc: ContextDocument) -> str:
        return ""


async def test_an_action_waits_with_one_message_and_runs_when_the_account_has_credit(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("inference.routing.router._MAX_INLINE_WAIT_SECONDS", 0.0)
    account, notices, cards = Account(), NoticeStore(), ApprovalStore()
    router = ModelDispatcher([account], models_db_path=tmp_path / "models.db")
    router._chain_router.catalog._publish(
        {"judge": ModelFacts("judge")}, [Endpoint("judge", "acme", "judge", 1e-6, 1e-6)]
    )
    router.set_provider_watch(ProviderMessages(notices))
    policy = ApprovalPolicy(
        mode_provider=lambda: ApprovalMode.AUTONOMOUS,
        unattended=UnattendedPolicy(),
        decider=MemoryDecider(Memory(), router),
        model_wait=ModelWait(retry_seconds=0.05),
    )
    interaction = UserInteraction(cards, policy=policy)
    card = Card.new(type=CardType.APPROVAL, task_id="t1", agent="bash", title="Run deploy?", message="npm run deploy")

    decision = asyncio.create_task(interaction.request_decision(card))
    await wait_until(lambda: interaction.tasks_waiting_for_model() == {"t1"}, what="the action waits for the model")

    assert interaction.tasks_waiting_for_model() == {"t1"}
    assert cards.pending() == [], "the fault is not a question for the user"
    (message,) = notices.waiting()
    assert message.title == "acme cannot answer" and "Your credit balance is too low." in message.message

    account.funded = True
    decided = await asyncio.wait_for(decision, 10)

    assert decided.status == ApprovalDecision.APPROVED
    assert notices.waiting() == [] and interaction.tasks_waiting_for_model() == frozenset()
