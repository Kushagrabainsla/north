"""The nightly check: does each thing that you connected to north still work, and if not, what can you do?

It used to run north's own tests. Of 39 failed checks from Oct 6 to Dec 4, one found a fault in north, and
a user could correct none of those faults. The tests are the developer's now (CONTRIBUTING.md).

The rules of this check:
- It checks only what you connected.
- North corrects what it can, for example it starts an MCP server again.
- One message for each problem, with what to do. The message goes when the problem is over.
- What you cannot correct goes to the log: a fault in north, and a check that could not tell.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from approval.notices import NoticeStore
from coding_agents.discovery import try_agents
from config import secret_store
from inference import InferenceRouter
from inference.exceptions import THE_NETWORK, WaitingFor
from jobs.scheduler import broken_schedules
from utils.net import online
from utils.power import fully_awake

logger = logging.getLogger(__name__)

_PROBLEM_CHARS = 400


@dataclass(frozen=True)
class Connection:
    """One thing north is connected to. *problem* is "" when it works, and *fix* says what you can do."""

    name: str
    problem: str = ""
    fix: str = ""
    told: bool = False  # its message is written where the problem was found


Check = Callable[[], Awaitable[list[Connection]]]


class ConnectionCheck:
    """Runs each check, and keeps one message on the dashboard for each problem."""

    def __init__(self, notices: NoticeStore, checks: Mapping[str, Check]) -> None:
        self._notices = notices
        self._checks = checks
        # The problems that last now. A message you dismissed does not come back for one of these.
        self._told: set[str] = set()

    async def run(self) -> str:
        # A closed laptop wakes for seconds at a time, which is not enough for an answer.
        if not fully_awake():
            raise WaitingFor("an awake laptop", "The laptop is asleep; the nightly check runs as soon as it is awake.")
        if not await online():
            raise WaitingFor(THE_NETWORK, "There is no internet, so north cannot tell which connections work.")
        found = await asyncio.gather(*(self._look(kind, check) for kind, check in self._checks.items()))
        connections = [connection for group in found for connection in group]
        broken = [connection.name for connection in connections if connection.problem]
        summary = f"Connections that work: {len(connections) - len(broken)} of {len(connections)}."
        return f"{summary} These need you: {', '.join(broken)}." if broken else summary

    async def _look(self, kind: str, check: Check) -> list[Connection]:
        try:
            connections = await check()
            self._tell(kind, connections)
        except Exception:  # one check that fails must not stop the others, and is not yours to correct
            logger.warning("The nightly check could not check %s", kind, exc_info=True)
            return []
        return connections

    def _tell(self, kind: str, connections: list[Connection]) -> None:
        prefix = f"connection:{kind}:"
        problems = {prefix + c.name: c for c in connections if c.problem and not c.told}
        for key in [prefix + c.name for c in connections if not c.problem]:
            self._notices.clear(key)
        for notice in self._notices.waiting():  # of something you removed since
            if notice.key and notice.key.startswith(prefix) and notice.key not in problems:
                self._notices.dismiss(notice.id)
        lasting = {key for key in self._told if key.startswith(prefix) and key in problems}
        self._told = {key for key in self._told if not key.startswith(prefix)} | set(problems)
        for key, connection in problems.items():
            if key in lasting or self._notices.open_with(key) is not None:
                continue
            said = secret_store.store().hide(" ".join(connection.problem.split()))[:_PROBLEM_CHARS].rstrip(".")
            self._notices.add(
                title=f"{connection.name} does not work",
                message=f"{said}." + (f"\n\nWhat to do: {connection.fix}" if connection.fix else ""),
                source="nightly check",
                key=key,
            )


# ---- the checks ----


async def model_providers(router: InferenceRouter) -> list[Connection]:
    """The router writes the message of a provider itself: the same one as when a call found the fault."""
    found = await router.check_providers()
    return [Connection(name, why, told=True) for name, why in found.items()]


async def coding_agents() -> list[Connection]:
    agents = [agent for agent in await try_agents() if agent.installed]
    return [
        Connection(agent.name) if agent.ready else Connection(agent.name, agent.detail or "It is not ready", agent.fix)
        for agent in agents
    ]


async def browser_profiles(
    profiles: list[Any], bridge: Any, loaded_in: Callable[[Path], dict[str, str]]
) -> list[Connection]:
    """Each existing Chrome profile you connected. Opens nothing: a closed Chrome is not a problem.

    *loaded_in* reads, from a Chrome data folder, which profile has north's extension and from which folder.
    """
    found = []
    for profile in profiles:
        folder = bridge.extension_dir(profile)
        if not profile.enabled or profile.context != "existing" or not folder.is_dir():
            continue
        works = await bridge.connected(profile) or (
            await asyncio.to_thread(loaded_in, Path(profile.data_directory))
        ).get(profile.profile_directory) == str(folder)
        found.append(
            Connection(f"Browser profile {profile.name}")
            if works
            else Connection(
                f"Browser profile {profile.name}",
                "North's extension is not in this Chrome profile any more",
                "Connect the profile again in Settings > Connections > Browser profiles.",
            )
        )
    return found


async def telegram(configured: bool, accepts_token: Callable[[], Awaitable[Any]]) -> list[Connection]:
    if not configured:
        return []
    try:
        await accepts_token()
    except ValueError as exc:
        return [
            Connection(
                "Telegram",
                f"Telegram did not accept the bot token: {exc}",
                "Paste the token from @BotFather again in Settings > Connections > Telegram.",
            )
        ]
    return [Connection("Telegram")]


async def mcp_servers(manager: Any, registry: Any) -> list[Connection]:
    """Each MCP server you added. One that does not answer is started again first."""
    fix = "Start it, or remove it, in Settings > Connections > MCP servers."
    return [Connection(f"MCP server {name}", why, fix) for name, why in (await manager.reconnect(registry)).items()]


async def schedules(rows: Callable[[], Awaitable[list[Mapping[str, Any]]]]) -> list[Connection]:
    """Only the schedules that cannot run: a schedule is not a connection, so one that works is not counted."""
    return [
        Connection(f"Schedule {name}", "North cannot read this schedule, so it does not run", "Make it again in Flows.")
        for name in broken_schedules(await rows())
    ]
