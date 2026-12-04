"""The nightly check tells you which of your connections does not work, and what you can do about it."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import orchestrator.connection_check as check
from approval.notices import NoticeStore
from coding_agents.discovery import Readiness
from inference.exceptions import WaitingFor
from orchestrator.connection_check import Connection, ConnectionCheck


@pytest.fixture(autouse=True)
def _awake_and_online(monkeypatch: pytest.MonkeyPatch) -> None:
    async def online() -> bool:
        return True

    monkeypatch.setattr(check, "fully_awake", lambda: True)
    monkeypatch.setattr(check, "online", online)


class Apps:
    """One kind of connection, whose state the test changes."""

    def __init__(self, *connections: Connection) -> None:
        self.connections = list(connections)

    async def __call__(self) -> list[Connection]:
        return self.connections


BROKEN = Connection("codex", "codex is logged out.", "Log in again.")


async def test_a_problem_is_one_message_with_what_to_do_and_goes_when_it_is_over() -> None:
    notices, agents = NoticeStore(), Apps(BROKEN, Connection("claude"))
    nightly = ConnectionCheck(notices, {"agents": agents})

    assert await nightly.run() == "Connections that work: 1 of 2. These need you: codex."
    await nightly.run()

    (message,) = notices.waiting()
    assert message.title == "codex does not work"
    assert message.message == "codex is logged out.\n\nWhat to do: Log in again."

    agents.connections = [Connection("codex"), Connection("claude")]
    assert await nightly.run() == "Connections that work: 2 of 2."
    assert notices.waiting() == []


async def test_a_message_you_dismissed_does_not_come_back_until_the_problem_is_new() -> None:
    notices, agents = NoticeStore(), Apps(BROKEN)
    nightly = ConnectionCheck(notices, {"agents": agents})
    await nightly.run()
    notices.dismiss(notices.waiting()[0].id)

    await nightly.run()
    assert notices.waiting() == []

    agents.connections = [Connection("codex")]
    await nightly.run()
    agents.connections = [BROKEN]
    await nightly.run()
    assert len(notices.waiting()) == 1


async def test_after_a_restart_the_open_message_is_not_written_again() -> None:
    notices = NoticeStore()
    await ConnectionCheck(notices, {"agents": Apps(BROKEN)}).run()
    await ConnectionCheck(notices, {"agents": Apps(BROKEN)}).run()

    assert len(notices.waiting()) == 1


async def test_the_message_of_a_connection_you_removed_goes_and_others_stay() -> None:
    notices, agents, apps = NoticeStore(), Apps(BROKEN), Apps(Connection("mail", "it stopped"))
    reminder = notices.add(title="Tea", message="Drink tea", source="reminder")
    nightly = ConnectionCheck(notices, {"agents": agents, "apps": apps})
    await nightly.run()

    agents.connections = []
    await nightly.run()

    assert {notice.title for notice in notices.waiting()} == {"mail does not work", reminder.title}


async def test_a_check_that_fails_stops_no_other_check_and_says_nothing_to_you() -> None:
    async def fails() -> list[Connection]:
        raise RuntimeError("a fault in north")

    notices = NoticeStore()

    assert await ConnectionCheck(notices, {"a": fails, "b": Apps(Connection("claude"))}).run() == (
        "Connections that work: 1 of 1."
    )
    assert notices.waiting() == []


async def test_with_no_network_or_a_closed_laptop_the_check_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    async def offline() -> bool:
        return False

    notices = NoticeStore()
    nightly = ConnectionCheck(notices, {"agents": Apps(BROKEN)})
    monkeypatch.setattr(check, "online", offline)
    with pytest.raises(WaitingFor, match="no internet"):
        await nightly.run()
    monkeypatch.setattr(check, "fully_awake", lambda: False)
    with pytest.raises(WaitingFor, match="asleep"):
        await nightly.run()

    assert notices.waiting() == []


async def test_a_provider_is_counted_and_its_own_message_is_not_doubled() -> None:
    async def check_providers() -> dict[str, str]:
        return {"acme": "no credit", "other": ""}

    notices = NoticeStore()
    router = SimpleNamespace(check_providers=check_providers)

    result = await ConnectionCheck(notices, {"providers": lambda: check.model_providers(router)}).run()

    assert result == "Connections that work: 1 of 2. These need you: acme."
    assert notices.waiting() == [], "the router writes the message of a provider"


async def test_only_the_coding_agents_you_installed_are_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    async def try_agents() -> list[Readiness]:
        return [
            Readiness("claude", installed=True, ready=True),
            Readiness("codex", installed=False, detail="`codex` is not installed"),
        ]

    monkeypatch.setattr(check, "try_agents", try_agents)

    assert await check.coding_agents() == [Connection("claude")]


class Bridge:
    def __init__(self, home: Path, connected: bool = False) -> None:
        self.home, self.is_connected = home, connected

    def extension_dir(self, profile) -> Path:
        return self.home / profile.name

    async def connected(self, _profile) -> bool:
        return self.is_connected


def _profile(name: str, **values) -> SimpleNamespace:
    base = {"enabled": True, "context": "existing", "data_directory": "/chrome", "profile_directory": f"P {name}"}
    return SimpleNamespace(name=name, **(base | values))


async def test_a_closed_chrome_is_not_a_problem_and_a_lost_extension_is(tmp_path: Path) -> None:
    for name in ("work", "home", "off"):
        (tmp_path / name).mkdir()
    profiles = [_profile("work"), _profile("home"), _profile("off", enabled=False), _profile("never-connected")]
    loaded = {"P work": str(tmp_path / "work")}

    work, home = await check.browser_profiles(profiles, Bridge(tmp_path), lambda _folder: loaded)

    assert not work.problem
    assert "extension is not in this Chrome profile" in home.problem and "Connect the profile again" in home.fix


async def test_telegram_is_checked_only_when_you_set_it_up() -> None:
    async def refused() -> str:
        raise ValueError("Unauthorized")

    assert await check.telegram(False, refused) == []
    (bot,) = await check.telegram(True, refused)
    assert "Unauthorized" in bot.problem and "@BotFather" in bot.fix


async def test_a_schedule_north_cannot_read_is_named() -> None:
    async def rows() -> list[dict]:
        return [{"name": "briefing", "hour": "not a number"}]

    (schedule,) = await check.schedules(rows)

    assert schedule.name == "Schedule briefing" and schedule.fix == "Make it again in Flows."


async def test_every_check_runs_with_the_parts_north_gives_it(tmp_path, monkeypatch, move_north_home, caplog) -> None:
    """A check that fails goes only to the log, so a wrong name in the wiring would stay hidden."""
    from config.strategy import NorthSettings
    from inference.cost_tracker import CostTracker
    from inference.dispatcher import ModelDispatcher
    from jobs.cron_store import UserCronStore
    from mcp_client.manager import McpManager
    from orchestrator import app
    from tools.registry import ToolRegistry

    async def try_agents() -> list[Readiness]:
        return []

    async def username(_token: str) -> str:
        return "north_bot"

    move_north_home(tmp_path)
    monkeypatch.setattr(check, "try_agents", try_agents)
    monkeypatch.setattr(app, "telegram_bot_username", username)
    deps = SimpleNamespace(
        notice_store=NoticeStore(),
        cost_tracker=CostTracker(ModelDispatcher([])),
        north_settings=NorthSettings(tmp_path / "settings.json"),
        mcp_manager=McpManager(),
        cron_store=UserCronStore(tmp_path / "jobs.db"),
    )

    nightly = app._connection_check(deps, ToolRegistry(auto_register=True, learned_dir=tmp_path / "learned"))

    assert set(nightly._checks) == {"providers", "agents", "browsers", "telegram", "mcp", "schedules"}
    await nightly.run()
    assert "could not check" not in caplog.text
