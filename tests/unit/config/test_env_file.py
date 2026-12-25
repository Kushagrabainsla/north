"""A secret saved from the dashboard is read back exactly as it was typed, or refused saying why."""

from __future__ import annotations

import pytest

from config.env_file import RETIRED_KEYS, remove_env_key, remove_retired_keys, write_env_key
from config.settings import Settings

TRICKY = ["p@ss w#rd", "$HOME and 'quotes' \"too\"", "back\\slash in it", "=equals=", "a\\nb"]


@pytest.mark.parametrize("password", TRICKY)
def test_a_password_is_read_back_exactly(tmp_path, password: str) -> None:
    """`p@ss w#rd` was cut at the `#`, read as a comment, when a value was written as it was."""
    write_env_key(tmp_path, "NORTH_GROQ_API_KEY", password)

    assert Settings(_env_file=tmp_path / ".env").groq_api_key == password
    assert (tmp_path / ".env").stat().st_mode & 0o777 == 0o600


def test_a_plain_value_is_written_as_it_is_and_can_be_removed(tmp_path) -> None:
    write_env_key(tmp_path, "NORTH_GROQ_API_KEY", "gsk_real")
    write_env_key(tmp_path, "NORTH_GEMINI_API_KEY", "gemini-real")
    remove_env_key(tmp_path, "NORTH_GROQ_API_KEY")

    assert (tmp_path / ".env").read_text() == "NORTH_GEMINI_API_KEY=gemini-real\n"


@pytest.mark.parametrize(
    ("value", "why"), [("two\nlines", "line break"), ("x${HOME}", '"\\$\\{"'), ("ends\\", "backslash")]
)
def test_a_value_the_file_cannot_hold_exactly_is_refused(tmp_path, value: str, why: str) -> None:
    with pytest.raises(ValueError, match=why):
        write_env_key(tmp_path, "NORTH_GROQ_API_KEY", value)
    assert not (tmp_path / ".env").exists()


def test_keys_an_older_north_saved_are_removed_and_the_rest_is_kept(tmp_path) -> None:
    """The Telegram bot token stayed in .env after Telegram was removed: nothing read it or removed it."""
    env = tmp_path / ".env"
    env.write_text(
        "NORTH_GROQ_API_KEY=gsk_real\n"
        "NORTH_TELEGRAM_BOT_TOKEN=123456:ABC-def\n"
        "export NORTH_TELEGRAM_ALLOWED_CHAT_IDS=42,43\n"
        "# NORTH_TELEGRAM_BOT_TOKEN was set by north setup\n",
        encoding="utf-8",
    )

    removed = remove_retired_keys(tmp_path)

    assert removed == list(RETIRED_KEYS)
    assert env.read_text() == "NORTH_GROQ_API_KEY=gsk_real\n# NORTH_TELEGRAM_BOT_TOKEN was set by north setup\n"
    assert env.stat().st_mode & 0o777 == 0o600
    assert Settings(_env_file=env).groq_api_key == "gsk_real"


def test_a_home_with_nothing_retired_is_left_untouched(tmp_path) -> None:
    assert remove_retired_keys(tmp_path) == []  # no .env at all
    write_env_key(tmp_path, "NORTH_GROQ_API_KEY", "gsk_real")
    before = (tmp_path / ".env").stat().st_mtime_ns

    assert remove_retired_keys(tmp_path) == []
    assert (tmp_path / ".env").stat().st_mtime_ns == before
