"""What each MCP tool sends or spends, read one time from its definition.

A send to another person and a spend are never auto-approved, never replayed and never
repeated in one task (`approval/unattended.py`). Each tool states those two facts on its
action. An MCP tool cannot: the protocol has no hint for either, and "reaches outside your
machine" is true of a search as much as of a sent email.

So north reads each changing tool one time, when its server starts. A model reads the tool's
name, description, parameters and hints, and answers the two questions. The answer is stored
with a digest of the definition, and the tool is read again only when its definition changes.
No model runs when a call is decided: `McpTool.describe` reads the stored answer.

A tool north could not read (no model, an unreadable reply) counts as one that sends, so north
asks more and never less. The next start of its server reads it again. You can correct a reading
on the Tools page, and your word stays when the definition changes.

The definition is the server's own text, so a server can lie in it. That is the trust north
already gives a server's read-only hint: the server is one you configured.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from inference.models import CompletionRequest
from utils.db import open_db_connection
from utils.prompts import load_prompt
from utils.text import extract_json

if TYPE_CHECKING:
    from inference.base import InferenceRouter
    from mcp_client.models import McpToolDefinition

logger = logging.getLogger(__name__)

COMPONENT = "mcp_tool_reader"
BY_NORTH = "north"
BY_YOU = "you"

# One model call reads this many tools: a server can offer a hundred.
_BATCH = 20
_DESCRIPTION_CHARS = 1200
_PARAMETER_CHARS = 200
_REASON_CHARS = 200
_UNTRUSTED_TAG = re.compile(r"</?\s*untrusted\s*>", re.IGNORECASE)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS mcp_tool_readings (
    server     TEXT NOT NULL,
    tool       TEXT NOT NULL,
    definition TEXT NOT NULL,
    sends      INTEGER NOT NULL,
    spends     INTEGER NOT NULL,
    reason     TEXT NOT NULL DEFAULT '',
    read_by    TEXT NOT NULL,
    read_at    TEXT NOT NULL,
    PRIMARY KEY (server, tool)
)
"""


@dataclass(frozen=True)
class Reading:
    """Whether one call of a tool sends something to another person, or spends money."""

    sends: bool
    spends: bool
    reason: str = ""
    # BY_NORTH, BY_YOU, or "" for a tool nobody has read yet.
    by: str = ""


NOT_READ = Reading(
    sends=True,
    spends=False,
    reason="North has not read this tool yet, so it counts as one that sends something to another person.",
)


def _digest(definition: McpToolDefinition) -> str:
    """What changes when the server changes what the tool is."""
    text = json.dumps(definition.model_dump(by_alias=True), sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def _as_read(definition: McpToolDefinition) -> str:
    """One tool as the model reads it: a line of JSON, long text cut."""
    properties = definition.input_schema.get("properties")
    parameters = {
        str(name): str(spec.get("description") or spec.get("type") or "")[:_PARAMETER_CHARS]
        for name, spec in (properties.items() if isinstance(properties, dict) else ())
        if isinstance(spec, dict)
    }
    hints = definition.annotations
    line = json.dumps(
        {
            "name": definition.name,
            "title": hints.title or "",
            "description": (definition.description or "")[:_DESCRIPTION_CHARS],
            "parameters": parameters,
            "hints": {
                "may delete or overwrite": hints.destructive_hint,
                "a repeated call changes nothing more": hints.idempotent_hint,
                "reaches outside the user's machine": hints.open_world_hint,
            },
        },
        default=str,
    )
    return _UNTRUSTED_TAG.sub("", line)


class ToolReadings:
    """North's stored answer, for each changing MCP tool, to "does one call send or spend?"."""

    def __init__(self, db_path: Path, inference_router: InferenceRouter | None = None) -> None:
        self._db_path = db_path
        self._inference_router = inference_router
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with open_db_connection(self._db_path) as conn:
            conn.execute(_SCHEMA)

    def of(self, server: str, definition: McpToolDefinition) -> Reading:
        """The reading of *definition*, or `NOT_READ` when there is none for the tool as it is now."""
        with open_db_connection(self._db_path) as conn:
            row = conn.execute(
                "SELECT definition, sends, spends, reason, read_by FROM mcp_tool_readings "
                "WHERE server = ? AND tool = ?",
                (server, definition.name),
            ).fetchone()
        if row is None:
            return NOT_READ
        digest, sends, spends, reason, by = row
        if by != BY_YOU and digest != _digest(definition):
            return NOT_READ
        return Reading(bool(sends), bool(spends), reason, by)

    async def read(self, server: str, definitions: list[McpToolDefinition]) -> None:
        """Read each tool of *server* that changes something and has no reading. A failure leaves it not read."""
        unread = [d for d in definitions if not d.annotations.read_only_hint and self.of(server, d) is NOT_READ]
        if not unread or self._inference_router is None:
            return
        for start in range(0, len(unread), _BATCH):
            await self._read_batch(self._inference_router, server, unread[start : start + _BATCH])

    def correct(self, server: str, definition: McpToolDefinition, *, sends: bool, spends: bool) -> Reading:
        """Store your own answer for a tool. North does not read the tool again."""
        reading = Reading(sends, spends, by=BY_YOU)
        self._save(server, definition, reading)
        return reading

    def forget(self, server: str) -> None:
        """Drop each reading of *server*, your own answers too: a server you removed.

        Another server can get the same name later. Your answer for the old one must not stand for it.
        """
        with open_db_connection(self._db_path) as conn:
            conn.execute("DELETE FROM mcp_tool_readings WHERE server = ?", (server,))

    async def _read_batch(self, router: InferenceRouter, server: str, batch: list[McpToolDefinition]) -> None:
        prompt = load_prompt("prompts/mcp_tool_reading.md").format(
            server=_UNTRUSTED_TAG.sub("", server),
            tools="\n".join(_as_read(definition) for definition in batch),
        )
        try:
            response = await router.complete(
                CompletionRequest(prompt=prompt, component=COMPONENT, json_mode=True, thinking=False)
            )
            reply = extract_json(response.text)
        except Exception:
            logger.warning(
                "MCP tool reading: the model call failed for %d tool(s) of %r - each counts as one that sends",
                len(batch),
                server,
                exc_info=True,
            )
            return
        answers = reply.get("tools") if isinstance(reply, dict) else None
        by_name = {definition.name: definition for definition in batch}
        read = 0
        for answer in answers if isinstance(answers, list) else ():
            reading = _reading(answer)
            definition = by_name.get(str(answer.get("name") or "")) if isinstance(answer, dict) else None
            if reading is None or definition is None:
                continue
            self._save(server, definition, reading)
            read += 1
        if read < len(batch):
            logger.warning(
                "MCP tool reading: %d of %d tool(s) of %r got no usable answer - each counts as one that sends",
                len(batch) - read,
                len(batch),
                server,
            )
        logger.info("MCP tool reading: read %d tool(s) of %r", read, server)

    def _save(self, server: str, definition: McpToolDefinition, reading: Reading) -> None:
        with open_db_connection(self._db_path) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO mcp_tool_readings "
                "(server, tool, definition, sends, spends, reason, read_by, read_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    server,
                    definition.name,
                    _digest(definition),
                    int(reading.sends),
                    int(reading.spends),
                    reading.reason,
                    reading.by,
                    datetime.now(UTC).isoformat(),
                ),
            )


def _reading(answer: Any) -> Reading | None:
    """The model's answer for one tool, or None when it is not two plain yes-or-no values."""
    if not isinstance(answer, dict):
        return None
    sends, spends = answer.get("sends_to_others"), answer.get("spends_money")
    if not isinstance(sends, bool) or not isinstance(spends, bool):
        return None
    return Reading(sends, spends, str(answer.get("reason") or "").strip()[:_REASON_CHARS], BY_NORTH)
