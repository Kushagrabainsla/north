"""The routes behind the meter in Settings."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from orchestrator.api_context import ApiServices, bind_services
from web import api as web_api


class _Readiness:
    def __init__(self) -> None:
        self.checks = 0

    def status(self) -> dict:
        return {"checking": self.checks > 0}

    def check(self) -> None:
        self.checks += 1

    def answer(self, question_id: int, yes: bool, reason: str = "") -> dict | None:
        return {"answer": "approved" if yes else "rejected", "why": reason} if question_id == 1 else None

    def take_back(self, question_id: int) -> bool:
        return question_id == 1


async def test_reading_the_meter_never_starts_a_check() -> None:
    """Opening Settings must not spend model calls."""
    kept = _Readiness()
    with bind_services(ApiServices(readiness=kept)):
        assert await web_api.readiness_status() == {"checking": False}
        assert kept.checks == 0
        assert await web_api.readiness_check() == {"checking": True}


async def test_without_a_meter_settings_shows_none() -> None:
    with bind_services(ApiServices()):
        assert await web_api.readiness_status() is None


async def test_an_answer_and_taking_it_back() -> None:
    with bind_services(ApiServices(readiness=_Readiness())):
        body = web_api.PracticeAnswer(yes=False, reason="too loud")
        assert await web_api.answer_practice_question(1, body) == {"answer": "rejected", "why": "too loud"}
        await web_api.take_back_practice_answer(1)
        for call in (web_api.answer_practice_question(2, body), web_api.take_back_practice_answer(2)):
            with pytest.raises(HTTPException) as refused:
                await call
            assert refused.value.status_code == 404
