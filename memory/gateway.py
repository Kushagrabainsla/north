"""Local implementation of the memory gateway. See docs/ARCHITECTURE.md Section 5.

The one door to memory: agents, tools, the web API, onboarding and the memory
pipelines read and write facts, notes and documents only through it. Two read
boundaries are enforced here: episodic task history is scoped to a principal's
own domain, and personal facts are scoped to the topics its domain has a use
for. Nothing in the store is secret - the fact scoping is about not carrying a
life story through a task that has no use for one. Each fact or document write
refreshes the profile once, so user.md never lags the facts it shows.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from memory.base import ContextStore, MemoryGateway
from memory.models import ContextDocument, MemoryContext, MemoryPrincipal
from memory.profile import core_card, move_rule_and_goal_facts, rebuild_profile
from utils.prompts import load_prompt
from utils.repository import repository_identity

if TYPE_CHECKING:
    from memory.episodic import EpisodicStore
    from memory.facts import FactStore
    from memory.use_store import MemoryUseStore

logger = logging.getLogger(__name__)

# A cap on the core card, for long judgement-rule or goal documents. ~12k chars
# is roughly 3k tokens.
_MAX_DOCUMENT_CHARS = 12_000

# Episode domains every agent may read in addition to its own (open-ended work).
_SHARED_EPISODE_DOMAINS = frozenset({"general"})

# Facts the user stated directly in conversation are filed under their context
# document rather than a topic. They are the highest-signal thing the store holds
# - the user said them, out loud, to north - so no domain is denied them.
_ALWAYS_ALLOWED_FACT_TOPICS = frozenset({"user", "identity"})

# Which fact topics each agent domain may read. A domain absent from this map is
# unrestricted, which keeps a newly added agent working rather than silently
# blind; restricting it is then a deliberate edit here.
#
# `engineering` is the narrow one on purpose. Measured against a real store, a
# coding prompt about a discount bug pulled "the user is familiar with PyTorch"
# and "designed the system to fail closed when checkpoint state cannot be
# verified" - the second matched on the word "fail". Skills and past projects
# read as relevant to a cosine score and are noise to the task, whereas how
# someone likes to work genuinely changes how an agent should behave.
_FACT_TOPICS_BY_DOMAIN: dict[str, frozenset[str]] = {
    "engineering": frozenset({"preferences"}),
}


@lru_cache(maxsize=1)
def _default_persona() -> str:
    """The shipped persona, used when soul.md has not been customized."""
    try:
        return load_prompt("prompts/soul.md").strip()
    except Exception:
        logger.warning("Default persona prompts/soul.md could not be loaded", exc_info=True)
        return ""


class LocalMemoryGateway(MemoryGateway):
    """Gateway over the local stores: facts, episodes, and context documents."""

    def __init__(
        self,
        context_store: ContextStore,
        fact_store: FactStore | None = None,
        episodic_store: EpisodicStore | None = None,
        use_store: MemoryUseStore | None = None,
    ) -> None:
        self._context_store = context_store
        self._fact_store = fact_store
        self._episodic_store = episodic_store
        # How often tasks used each fact they were given (#85); ranks facts with similarity (#91).
        self._use_store = use_store

    async def principal_for(self, name: str, domain: str | None = None, workspace: str = "") -> MemoryPrincipal:
        identity = await asyncio.to_thread(repository_identity, workspace) if workspace else None
        return MemoryPrincipal(
            name=name,
            domain=domain,
            allowed_domains=self._allowed_episode_domains(domain),
            allowed_fact_topics=self._allowed_fact_topics(domain),
            project_id=identity.project_id if identity else "",
            workspace_id=identity.workspace_id if identity else "",
        )

    async def recall(
        self,
        principal: MemoryPrincipal,
        query: str,
        *,
        fact_limit: int = 10,
        episode_limit: int = 3,
    ) -> MemoryContext:
        facts, episodes = await self._search(principal, query, fact_limit, episode_limit)
        # A principal allowed to read every topic always gets the core card of the
        # profile, not just when facts come back empty.
        #
        # Broad questions - "what do you know about me?", "who am I" - have no
        # single best fact, and ranking cannot find one: against a real store
        # every fact scored within 0.09 of the top, so the cutoff kept three
        # essentially arbitrary ones and the user's own name sat at rank 17. north
        # answered that it knew three things, none of them who it was talking to.
        # Detecting such a question from the scores does not work either: the
        # "peakiness" of broad and focused questions overlaps completely.
        #
        # Only the core card, not the whole profile (9-12k characters): in 47
        # judged tasks the other topics were used once. They come through the
        # search when a task names them, and through the search_memory tool.
        # Topic-scoped callers never see the card: it would return by another
        # route what the scoping excluded.
        unrestricted = principal.allowed_fact_topics is None
        documents = await self._read_core_card() if unrestricted else []
        if documents:
            # The card renders facts as "- <fact>" lines. A recalled fact that the
            # card already shows is the same text twice: 31% of recalled facts in
            # 196 replayed tasks (experiments/memory_recall, #86). Only the card
            # counts, so a fact from another topic still comes through.
            shown = "\n".join(documents)
            facts = [(fid, text) for fid, text in facts if f"- {text}" not in shown]
        facts_kept, notes_kept = await self._kept(principal)
        return MemoryContext(
            facts=[text for _, text in facts],
            episodes=[text for _, text in episodes],
            documents=documents,
            fact_ids=[fid for fid, _ in facts],
            episode_ids=[eid for eid, _ in episodes],
            facts_kept=facts_kept,
            notes_kept=notes_kept,
        )

    async def _kept(self, principal: MemoryPrincipal) -> tuple[int, int]:
        """How many facts and notes this principal could find with search_memory; (0, 0) on any error."""
        try:
            facts = (
                0 if self._fact_store is None else await self._fact_store.count_findable(principal.allowed_fact_topics)
            )
            notes = (
                0
                if self._episodic_store is None or not principal.allowed_domains
                else await self._episodic_store.count(principal.allowed_domains)
            )
        except Exception:
            logger.warning("MemoryGateway: counting memory failed", exc_info=True)
            return 0, 0
        return facts, notes

    async def search(
        self,
        principal: MemoryPrincipal,
        query: str,
        *,
        fact_limit: int = 10,
        note_limit: int = 5,
    ) -> MemoryContext:
        facts, notes = await self._search(principal, query, fact_limit, note_limit)
        return MemoryContext(
            facts=[text for _, text in facts],
            episodes=[text for _, text in notes],
            fact_ids=[fid for fid, _ in facts],
            episode_ids=[eid for eid, _ in notes],
        )

    async def _search(
        self, principal: MemoryPrincipal, query: str, fact_limit: int, note_limit: int
    ) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        """(fact id, text) and (note id, text) pairs for *query*: the one search recall and search share."""
        facts, notes = await asyncio.gather(
            self._recall_facts(query, fact_limit, principal.allowed_fact_topics),
            self._recall_episodes(principal, query, note_limit),
        )
        return facts, notes

    @property
    def use_store(self) -> MemoryUseStore | None:
        return self._use_store

    async def check(self) -> None:
        await self._context_store.read(ContextDocument.SOUL)

    # ------------------------------------------------------------ facts -- #

    @property
    def keeps_facts(self) -> bool:
        return self._fact_store is not None

    async def add_fact(self, content: str, category: str = "user", **details: Any) -> bool:
        if self._fact_store is None:
            return False
        inserted = await self._fact_store.add_fact(content, category, **details)
        # Also when nothing new was inserted: a restated fact can be confirmed or re-dated.
        await self.refresh_profile()
        return inserted

    async def update_fact(
        self,
        fact_id: str,
        content: str,
        category: str | None = None,
        dates: tuple[str | None, str | None] | None = None,
    ) -> bool:
        if self._fact_store is None:
            return False
        updated = await self._fact_store.update_fact(fact_id, content, category, dates)
        if updated:
            await self.refresh_profile()
        return updated

    async def delete_fact(self, fact_id: str) -> bool:
        if self._fact_store is None:
            return False
        deleted = await self._fact_store.delete_fact(fact_id)
        if deleted:
            await self.refresh_profile()
        return deleted

    async def forget_facts(self, fact_ids: Iterable[str]) -> list[str]:
        if self._fact_store is None:
            return []
        forgotten = await self._fact_store.forget(fact_ids)
        await self.refresh_profile()
        return forgotten

    async def matching_facts(self, what: str) -> list[dict]:
        return [] if self._fact_store is None else await self._fact_store.matching(what)

    async def list_facts(self, category: str | None = None) -> list[dict]:
        return [] if self._fact_store is None else await self._fact_store.all_facts(category)

    async def count_facts_in(self, categories: Iterable[str]) -> int:
        return 0 if self._fact_store is None else await self._fact_store.count_in_categories(categories)

    async def fact_abouts(self) -> list[str]:
        return [] if self._fact_store is None else await self._fact_store.abouts()

    # ------------------------------------------------------------ notes -- #
    # Notes are not part of the profile, so writing one does not refresh it.

    async def record_note(
        self,
        task_id: str,
        domain: str,
        summary: str,
        outcome: str = "success",
        project_id: str = "",
        workspace_id: str = "",
    ) -> None:
        if self._episodic_store is not None:
            await self._episodic_store.record(task_id, domain, summary, outcome, project_id, workspace_id)

    async def recent_notes(self, limit: int = 50) -> list[dict]:
        return [] if self._episodic_store is None else await self._episodic_store.recent(limit=limit)

    async def successful_notes(self, domains: frozenset[str]) -> list[tuple[str, str, list[float] | None]]:
        return [] if self._episodic_store is None else await self._episodic_store.list_successful(domains)

    # -------------------------------------------------------- documents -- #

    async def read_document(self, doc: ContextDocument) -> str:
        return await self._safe_read(doc)

    async def read_persona(self) -> str:
        return (await self._safe_read(ContextDocument.SOUL)).strip() or _default_persona()

    async def write_document(self, doc: ContextDocument, content: str) -> None:
        await self._context_store.write(doc, content)
        await self.refresh_profile()

    async def append_document(self, doc: ContextDocument, delta: str) -> None:
        await self._context_store.append(doc, delta)
        await self.refresh_profile()

    async def delete_document(self, doc: ContextDocument) -> None:
        await self._context_store.delete(doc)
        await self.refresh_profile()

    # --------------------------------------------------------- upkeep -- #

    async def refresh_profile(self) -> None:
        await rebuild_profile(self._fact_store, self._context_store)

    async def maintain(self) -> None:
        """Order matters: dedup compares vectors, so it runs *after* every fact has one from the current model.

        Each step is a no-op on a store that is already consistent. Run after the
        server is serving - until it finishes, recall falls back to recency
        rather than failing.
        """
        if self._fact_store is None:
            return
        embedded = await self._fact_store.backfill_embeddings()
        merged = await self._fact_store.deduplicate()
        dated = await self._fact_store.date_facts()
        await move_rule_and_goal_facts(self._fact_store, self._context_store)
        if embedded or merged or dated:
            logger.info(
                "Fact store: re-embedded %d fact(s), merged %d duplicate(s), dated %d",
                embedded,
                merged,
                dated,
            )
        # Facts learned, superseded or recovered since the last write belong in the profile.
        await self.refresh_profile()

    async def date_facts(self) -> int:
        if self._fact_store is None:
            return 0
        dated = await self._fact_store.date_facts()
        await self.refresh_profile()
        return dated

    # ------------------------------------------------------------------ #

    async def _recall_facts(
        self, query: str, limit: int, allowed_topics: frozenset[str] | None = None
    ) -> list[tuple[str, str]]:
        if self._fact_store is None:
            return []
        try:
            # No count() pre-check: search() already returns [] on an empty store,
            # and the extra round trip ran on every agent's recall path.
            return await self._fact_store.search_with_ids(
                query, max_results=limit, allowed_categories=allowed_topics, boost=self._fact_boosts
            )
        except Exception:
            logger.warning("MemoryGateway: fact search failed", exc_info=True)
            return []

    def _fact_boosts(self, fact_ids: list[str]) -> dict[str, float]:
        """The use score of each fact, keyed by its store id; empty without a use store."""
        if self._use_store is None:
            return {}
        try:
            boosts = self._use_store.boosts(f"fact:{fid}" for fid in fact_ids)
        except Exception:
            logger.warning("MemoryGateway: reading memory use failed", exc_info=True)
            return {}
        return {key.split(":", 1)[1]: value for key, value in boosts.items()}

    async def _recall_episodes(self, principal: MemoryPrincipal, query: str, limit: int) -> list[tuple[str, str]]:
        if self._episodic_store is None or not principal.allowed_domains:
            return []
        try:
            return await self._episodic_store.search_with_ids(
                query,
                max_results=limit,
                allowed_domains=principal.allowed_domains,
                project_id=principal.project_id,
                workspace_id=principal.workspace_id,
            )
        except Exception:
            logger.warning("MemoryGateway: episodic search failed", exc_info=True)
            return []

    async def _read_core_card(self) -> list[str]:
        """The core card of the profile as a one-item list, cut at _MAX_DOCUMENT_CHARS; [] when it is empty."""
        text = core_card(await self._safe_read(ContextDocument.USER))
        if not text:
            return []
        if len(text) > _MAX_DOCUMENT_CHARS:
            omitted = len(text) - _MAX_DOCUMENT_CHARS
            text = text[:_MAX_DOCUMENT_CHARS] + f"\n\n[…{omitted} chars omitted - document too large]"
        return [text]

    async def _safe_read(self, doc: ContextDocument) -> str:
        try:
            return await self._context_store.read(doc) or ""
        except Exception:
            logger.warning("MemoryGateway: failed to read %s", doc, exc_info=True)
            return ""

    @staticmethod
    def _allowed_fact_topics(domain: str | None) -> frozenset[str] | None:
        """Fact topics this domain may read, or None for no restriction.

        A system principal (no domain) is unrestricted: it is north asking about
        the user on the user's behalf, which is the case that needs everything.
        """
        if domain is None:
            return None
        scoped = _FACT_TOPICS_BY_DOMAIN.get(domain)
        if scoped is None:
            return None
        return scoped | _ALWAYS_ALLOWED_FACT_TOPICS

    @staticmethod
    def _allowed_episode_domains(domain: str | None) -> frozenset[str]:
        """Episodes a principal may read: its own domain plus the shared set.

        A system principal (no domain) recalls no episodes.
        """
        if domain is None:
            return frozenset()
        return frozenset({domain}) | _SHARED_EPISODE_DOMAINS
