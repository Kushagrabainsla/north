"""The text each tool is found by: its retrieval profile."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol


class ToolMetadata(Protocol):
    name: str
    description: str
    parameters_schema: dict


def tool_retrieval_profile(tool: ToolMetadata) -> str:
    """Describe identity, purpose, and argument semantics for retrieval only."""
    fields = [
        f"Tool name: {tool.name.replace('_', ' ')} ({tool.name}).",
        tool.description,
    ]
    parameters = getattr(tool, "parameters_schema", {})
    properties = parameters.get("properties", {}) if isinstance(parameters, dict) else {}
    if isinstance(properties, dict):
        for name, value in properties.items():
            if not isinstance(value, dict):
                continue
            detail = str(value.get("description", ""))
            choices = value.get("enum")
            if choices:
                detail = f"{detail} Choices: {', '.join(map(str, choices))}."
            fields.append(f"Argument {name.replace('_', ' ')}: {detail}".strip())
    return "\n".join(fields)


def tool_index_documents(tools: Iterable[ToolMetadata]) -> list[tuple[str, str]]:
    """Build the one canonical set of profiles consumed by every tool index."""
    return [(tool.name, tool_retrieval_profile(tool)) for tool in tools]
