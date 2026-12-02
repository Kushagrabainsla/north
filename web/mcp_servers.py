"""The dashboard's MCP servers panel: the servers you connected, their tools, and add, remove, start again.

North ships no server. Each one here is one you added, on this panel or in `<NORTH_HOME>/mcp.json`.
A server that does not start is not added: the answer says why, and you can correct the form.
No route returns the value of a key, only its name. What you do here is yours, so it asks nothing
(CODING_STYLE §7.3).

The web layer may not import `mcp_client` (architecture/modules.yaml). It reaches the manager through
`current_services()` and gives it a server as plain data.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shlex
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from exceptions import NorthError
from orchestrator.api_context import current_services

from .extensions import _tool_reading

logger = logging.getLogger(__name__)
router = APIRouter(tags=["web"])

# A server's name is part of each of its tools' names (`mcp__<server>__<tool>`), which a model must be able to call.
_NAME = re.compile(r"[a-z][a-z0-9_-]{0,39}")


class ServerAdd(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=40)
    # The command that starts a local server, as you type it in a terminal, or the address of a hosted one.
    target: str = Field(min_length=1, max_length=2_000)
    # One `NAME=value` on each line: environment variables for a local server, request headers for a hosted one.
    keys: str = Field("", max_length=8_000)


def _keys(text: str) -> dict[str, str]:
    keys: dict[str, str] = {}
    for line in filter(None, (line.strip() for line in text.splitlines())):
        name, found, value = line.partition("=")
        if not found or not name.strip():
            raise HTTPException(status_code=422, detail="Write each key on its own line, as NAME=value.")
        keys[name.strip()] = value.strip()
    return keys


def _entry(body: ServerAdd) -> dict[str, Any]:
    """The server as mcp.json holds it: a hosted one by its address, a local one by its command."""
    target, keys = body.target.strip(), _keys(body.keys)
    if target.startswith(("http://", "https://")):
        return {"url": target, "headers": keys}
    try:
        command, *args = shlex.split(target)
    except ValueError:  # a quote that is not closed, or nothing but spaces
        raise HTTPException(status_code=422, detail="North cannot read that command. Check its quotes.") from None
    return {"command": command, "args": args, "env": keys}


def _target(config: Any) -> str:
    """Where a server is: its command line, or its address with no query (a query can hold a key)."""
    if config.url:
        return urlunsplit(urlsplit(config.url)._replace(query="", fragment=""))
    return shlex.join([config.command, *config.args])


def _rows() -> list[dict[str, Any]]:
    services = current_services()
    registry = services.require("tool_registry")
    tools: dict[str, list[dict[str, Any]]] = {}
    for tool in registry.all_tools():
        if server := getattr(tool, "server_name", None):
            tools.setdefault(server, []).append(
                {
                    "name": tool.name,
                    "title": tool.tool_def.name,
                    "description": tool.description,
                    "mutating": tool.is_mutating,
                    "reading": _tool_reading(tool),
                }
            )
    return [
        {
            "name": server.name,
            "kind": "hosted" if server.config.url else "local",
            "target": _target(server.config),
            # Names only. A value never leaves north again.
            "keys": sorted(server.config.headers if server.config.url else server.config.env),
            "state": server.state,
            "detail": server.detail,
            "tools": sorted(tools.get(server.name, []), key=lambda tool: tool["name"]),
        }
        for server in services.require("mcp_manager").servers()
    ]


async def _row(name: str) -> dict[str, Any]:
    rows = await asyncio.to_thread(_rows)
    return next(row for row in rows if row["name"] == name)


@router.get("/mcp")
async def list_servers() -> dict[str, Any]:
    return {"servers": await asyncio.to_thread(_rows)}


@router.post("/mcp", status_code=201)
async def add_server(body: ServerAdd) -> dict[str, Any]:
    """Start a server and, when it starts, keep it. One that does not start is not kept, and the answer says why."""
    services = current_services()
    name = body.name.strip()
    if not _NAME.fullmatch(name):
        raise HTTPException(
            status_code=422,
            detail="A name is lowercase letters, digits, hyphens and underscores, starting with a letter.",
        )
    manager, entry = services.require("mcp_manager"), _entry(body)
    if any(row["name"] == name for row in await asyncio.to_thread(_rows)):
        raise HTTPException(status_code=409, detail=f"There is already an MCP server named {name!r}.")
    try:
        await manager.add(name, entry, services.require("tool_registry"))
    except (ValueError, NorthError) as exc:  # not a usable entry, or the server did not start
        raise HTTPException(status_code=422, detail=f"North did not add {name!r}: {exc}.") from None
    logger.info("MCP: server %r added from the dashboard", name)  # the name only, never its keys
    return await _row(name)


@router.post("/mcp/{name}/start")
async def start_server(name: str) -> dict[str, Any]:
    """Start a server again: one that failed, one whose connection ended, or one written to mcp.json by hand."""
    services = current_services()
    if not await services.require("mcp_manager").restart(name, services.require("tool_registry")):
        raise HTTPException(status_code=404, detail=f"There is no MCP server named {name!r} that is on.")
    return await _row(name)


@router.delete("/mcp/{name}", status_code=204)
async def remove_server(name: str) -> None:
    """Stop a server and forget it: its tools, what north read about them, and its entry in mcp.json."""
    services = current_services()
    try:
        removed = await services.require("mcp_manager").remove(name, services.require("tool_registry"))
    except NorthError as exc:  # mcp.json is not readable, so north does not write it
        raise HTTPException(status_code=422, detail=f"North did not remove {name!r}: {exc}.") from None
    if not removed:
        raise HTTPException(status_code=404, detail=f"There is no MCP server named {name!r}.")
    logger.info("MCP: server %r removed from the dashboard", name)
