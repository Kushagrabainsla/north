"""Memory layer interfaces. See docs/ARCHITECTURE.md Section 5.

Holds the two base ABCs: ``ContextStore`` (the context documents) and
``MemoryGateway`` (the one door to memory: every read and write of facts,
notes and documents goes through it). Context documents and facts are
non-sensitive; the gateway's read boundary is episodic task history, scoped per
``MemoryPrincipal`` to its own domain.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable
from typing import Any

from memory.models import ContextDocument, MemoryContext, MemoryPrincipal


class ContextStore(ABC):
    """Read, write and delete the context documents."""

    @abstractmethod
    async def read(self, document: ContextDocument) -> str:
        """Return the full text of `document`. A document that has never been
        written reads as an empty string, not an error."""

    @abstractmethod
    async def write(self, document: ContextDocument, content: str) -> None:
        """Overwrite `document` with `content`."""

    @abstractmethod
    async def append(self, document: ContextDocument, delta: str) -> None:
        """Append `delta` to `document`, separated from existing content by a
        single newline. If the document does not exist, create it."""

    @abstractmethod
    async def delete(self, document: ContextDocument) -> None:
        """Remove `document`; it then reads as an empty string."""


class MemoryGateway(ABC):
    """The one door to north's memory: every read and every write goes through it.

    A fact or document write refreshes the profile (user.md) once after it
    succeeds, so no caller rebuilds it and none can forget to. Notes are not in
    the profile, so a note write does not.
    """

    # ----------------------------------------------------------- recall -- #

    @abstractmethod
    async def principal_for(self, name: str, domain: str | None = None, workspace: str = "") -> MemoryPrincipal:
        """Build the principal for a caller (the episode domains it may read)."""

    @abstractmethod
    async def recall(
        self,
        principal: MemoryPrincipal,
        query: str,
        *,
        fact_limit: int = 10,
        episode_limit: int = 3,
    ) -> MemoryContext:
        """Return the memory relevant to *query* for *principal*.

        The matching facts and episodes, and for a principal that may read every
        topic the core card of the profile. Episodes are filtered to the
        principal's domains.
        """

    @abstractmethod
    async def search(
        self,
        principal: MemoryPrincipal,
        query: str,
        *,
        fact_limit: int = 10,
        note_limit: int = 5,
    ) -> MemoryContext:
        """The facts and notes matching *query*, by the same search as recall, without the core card."""

    @abstractmethod
    async def check(self) -> None:
        """Raise when memory cannot be read. For the health probe."""

    # ------------------------------------------------------------ facts -- #

    @property
    @abstractmethod
    def keeps_facts(self) -> bool:
        """Whether a fact store is wired; without one, user facts go to their document."""

    @abstractmethod
    async def add_fact(self, content: str, category: str = "user", **details: Any) -> bool:
        """Store one fact; True when a new row was inserted. See FactStore.add_fact for *details*."""

    @abstractmethod
    async def update_fact(
        self,
        fact_id: str,
        content: str,
        category: str | None = None,
        dates: tuple[str | None, str | None] | None = None,
    ) -> bool:
        """Change a fact's text, and its topic or dates when given; False when there is no such fact."""

    @abstractmethod
    async def delete_fact(self, fact_id: str) -> bool:
        """Delete one fact; False when there is no such fact."""

    @abstractmethod
    async def forget_facts(self, fact_ids: Iterable[str]) -> list[str]:
        """Delete these facts and the earlier values of what they are about; return the texts deleted."""

    @abstractmethod
    async def matching_facts(self, what: str) -> list[dict]:
        """The facts, current or earlier, whose text or label holds every word of *what*."""

    @abstractmethod
    async def list_facts(self, category: str | None = None) -> list[dict]:
        """Every fact, or those in *category*, without embeddings."""

    @abstractmethod
    async def count_facts_in(self, categories: Iterable[str]) -> int:
        """How many facts sit in any of *categories*."""

    @abstractmethod
    async def fact_abouts(self) -> list[str]:
        """What the current facts about the user are about, most recently stated first."""

    # ------------------------------------------------------------ notes -- #

    @abstractmethod
    async def record_note(
        self,
        task_id: str,
        domain: str,
        summary: str,
        outcome: str = "success",
        project_id: str = "",
        workspace_id: str = "",
    ) -> None:
        """Keep the note on one ended task, replacing an earlier note on the same task."""

    @abstractmethod
    async def recent_notes(self, limit: int = 50) -> list[dict]:
        """The newest task notes, without their vectors."""

    @abstractmethod
    async def successful_notes(self, domains: frozenset[str]) -> list[tuple[str, str, list[float] | None]]:
        """``(task_id, summary, embedding)`` of the successful notes in *domains*."""

    # -------------------------------------------------------- documents -- #

    @abstractmethod
    async def read_document(self, doc: ContextDocument) -> str:
        """Return the full text of a context document ('' if it does not exist)."""

    @abstractmethod
    async def read_persona(self) -> str:
        """Return north's persona text (soul.md), or the shipped default."""

    @abstractmethod
    async def write_document(self, doc: ContextDocument, content: str) -> None:
        """Overwrite a context document."""

    @abstractmethod
    async def append_document(self, doc: ContextDocument, delta: str) -> None:
        """Append a line to a context document, creating it if needed."""

    @abstractmethod
    async def delete_document(self, doc: ContextDocument) -> None:
        """Delete a context document."""

    # --------------------------------------------------------- upkeep -- #

    @abstractmethod
    async def refresh_profile(self) -> None:
        """Rewrite user.md from the facts and the goal and rule documents. Never raises."""

    @abstractmethod
    async def maintain(self) -> None:
        """Bring the facts into the current embedding space, merge, date and move them, then refresh."""

    @abstractmethod
    async def date_facts(self) -> int:
        """Give dates to facts that have none yet, then refresh; return how many were dated."""
