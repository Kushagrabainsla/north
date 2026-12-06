"""search_memory - look up what north remembers, when the memory a task was given does not hold it.

A task gets the core card of the profile and the facts and notes that match its
prompt. The rest of the profile (school, jobs, projects, skills, ...) is used in
few tasks, so it is not sent every time. This tool finds it on demand, by the
same search recall uses (MemoryGateway.search). It only reads.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from tools.base import Tool
from tools.models import ToolInput, ToolOutput

if TYPE_CHECKING:
    from memory.base import MemoryGateway

_DEFAULT_LIMIT = 10
_MAX_LIMIT = 20


class SearchMemoryTool(Tool):
    """Search the user's facts and the notes of past tasks."""

    name = "search_memory"
    description = (
        "Search what north remembers about the user and about past tasks. Use it when the task needs something "
        "about the user or about past work that is not in the memory already given: a detail from a past task, "
        "or a fact about the user's school, job, projects or skills. Search with specific words "
        "('thesis advisor', 'resume file', 'flaky test fix'), not a whole question. "
        "Returns matching facts, with their dates, and dated notes from past tasks."
    )
    model_reads_formatted = True
    parameters_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Specific words for what to find."},
            "limit": {
                "type": "integer",
                "description": f"Most facts to return (default {_DEFAULT_LIMIT}, at most {_MAX_LIMIT}); "
                "notes are half of it.",
            },
        },
        "required": ["query"],
    }

    def __init__(self, memory: MemoryGateway) -> None:
        self._memory = memory

    async def run(self, input: ToolInput) -> ToolOutput:
        query = str(input.params.get("query") or "").strip()
        if not query:
            return ToolOutput(success=False, error="Give `query`: specific words for what to find.")
        try:
            limit = int(input.params.get("limit") or _DEFAULT_LIMIT)
        except (TypeError, ValueError):
            limit = _DEFAULT_LIMIT
        limit = max(1, min(limit, _MAX_LIMIT))
        # The same principal as a chat task: every fact topic, and the shared notes.
        principal = await self._memory.principal_for("north", "general")
        found = await self._memory.search(principal, query, fact_limit=limit, note_limit=max(1, limit // 2))
        return ToolOutput(success=True, data={"query": query, "facts": found.facts, "notes": found.episodes})

    def format_output(self, data: dict[str, Any]) -> str:
        facts, notes = data.get("facts") or [], data.get("notes") or []
        if not facts and not notes:
            return f"Nothing in memory matches {data.get('query')!r}. Try other words."
        parts = []
        if facts:
            parts.append("Facts:\n" + "\n".join(f"- {fact}" for fact in facts))
        if notes:
            parts.append("Notes from past tasks:\n" + "\n".join(f"- {note}" for note in notes))
        return "\n\n".join(parts)
