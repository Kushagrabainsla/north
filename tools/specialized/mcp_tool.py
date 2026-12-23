"""Dynamic Tool adapter for Model Context Protocol (MCP) servers."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from mcp_client.client import McpClient, McpError
from mcp_client.models import McpToolDefinition
from tools.base import Tool
from tools.models import ToolInput, ToolOutput
from tools.specialized.mcp_readings import BY_YOU, NOT_READ, Reading, ToolReadings

if TYPE_CHECKING:
    from approval.approvals import Request

_NORTH_CONTEXT_PARAMS = frozenset({"workspace", "task_id"})


class McpTool(Tool):
    """Wraps an external tool exposed by an MCP server."""

    reads_outside = True

    def __init__(
        self,
        server_name: str,
        client: McpClient,
        tool_def: McpToolDefinition,
        readings: ToolReadings | None = None,
    ) -> None:
        self.server_name = server_name
        self.client = client
        self.tool_def = tool_def
        self._original_name = tool_def.name
        self._readings = readings

        self.name = f"mcp__{server_name}__{tool_def.name}"
        self.description = tool_def.description or f"MCP tool '{tool_def.name}' from '{server_name}' server"
        self.parameters_schema = tool_def.input_schema or {"type": "object", "properties": {}}
        # The server's own word on whether the tool only reads. A server is one you
        # configured, so its read-only hint is trusted; without it, every call is
        # treated as a change and goes to the approval layer.
        self.is_mutating = not tool_def.annotations.read_only_hint

    @property
    def reading(self) -> Reading | None:
        """Whether one call sends or spends, as north read it or you set it; None for a tool that only reads.

        A tool nobody has read counts as one that sends (`tools.specialized.mcp_readings`).
        """
        if not self.is_mutating:
            return None
        if self._readings is None:
            return NOT_READ
        return self._readings.of(self.server_name, self.tool_def)

    def correct_reading(self, *, sends: bool, spends: bool) -> Reading:
        """Store your own answer for this tool, from the Tools page."""
        if self._readings is None or not self.is_mutating:
            raise ValueError(f"{self.name} has no reading to correct")
        return self._readings.correct(self.server_name, self.tool_def, sends=sends, spends=spends)

    def _arguments(self, input: ToolInput) -> dict[str, Any]:
        # Runtime context belongs to North, not a strict external tool signature.
        # A server may legitimately declare these names as its own arguments.
        declared = self.parameters_schema.get("properties", {})
        return {
            name: value for name, value in input.params.items() if name not in _NORTH_CONTEXT_PARAMS or name in declared
        }

    async def describe(self, input: ToolInput) -> Request:
        """The call as facts: which server and tool, its arguments, what the server says it does, and whether
        it sends or spends."""
        from approval.approvals import Request
        from approval.policy import Action, ActionKind

        args = json.dumps(self._arguments(input), sort_keys=True, default=str)
        hints = self.tool_def.annotations
        # MCP has no hint for a send or a spend, so the two facts are north's one-time reading of the tool.
        reading = self.reading or Reading(sends=False, spends=False)
        who = "You said" if reading.by == BY_YOU else "North read that"
        said = [
            line
            for line, present in (
                ("The server says it may delete or overwrite things.", hints.destructive_hint),
                ("The server says it reaches outside your machine.", hints.open_world_hint),
                (reading.reason, reading is NOT_READ),
                (f"{who} it sends something to another person.", reading.by and reading.sends),
                (f"{who} it spends money.", reading.by and reading.spends),
            )
            if present
        ]
        name = hints.title or self._original_name
        message = "\n".join([f"**{name}** on MCP server `{self.server_name}`", f"```json\n{args}\n```", *said])
        return Request(
            action=Action(
                agent=self.name,
                kind=ActionKind.MCP,
                summary=f"{self.server_name}: {self._original_name} {args}",
                operation=self._original_name,
                command=self.server_name,
                args=args,
                details="\n".join(said),
                reaches_third_party=reading.sends,
                spends_money=reading.spends,
            ),
            title=f"{name} ({self.server_name}) - Approval Required",
            message=message,
        )

    def format_output(self, data: dict[str, Any]) -> str:
        text = data.get("text")
        if text:
            return str(text)
        return str(data)

    async def run(self, input: ToolInput) -> ToolOutput:
        try:
            result = await self.client.call_tool(self._original_name, self._arguments(input))
        except McpError as exc:
            return ToolOutput(success=False, error=f"MCP tool {self.name!r} failed: {exc}")
        except Exception as exc:
            return ToolOutput(success=False, error=f"Unexpected error in MCP tool {self.name!r}: {exc}")

        if result.is_error:
            error_msgs = []
            for item in result.content:
                if item.get("type") == "text":
                    error_msgs.append(item.get("text", ""))
            return ToolOutput(success=False, error="\n".join(error_msgs) or "MCP tool returned an error")

        texts = []
        for item in result.content:
            if item.get("type") == "text":
                texts.append(item.get("text", ""))

        full_text = "\n".join(texts)
        return ToolOutput(
            success=True,
            data={"text": full_text, "raw_content": result.content},
        )
