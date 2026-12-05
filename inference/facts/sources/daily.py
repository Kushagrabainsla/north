"""A public JSON catalog, fetched once a day and cached on disk.

A catalog changes slowly, so one copy a day is enough. On any fetch error the
cached copy is used: stale facts beat no facts, and the fetch time travels with
every fact so staleness stays visible.
"""

from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from inference.facts.models import ModelFacts

logger = logging.getLogger(__name__)

REFRESH_INTERVAL = timedelta(days=1)
_FETCH_TIMEOUT_SECONDS = 30.0


class DailyCatalog(ABC):
    """Daily fetch of one public catalog, never fatal. A subclass says where it is and how to read it."""

    name: str
    url: str

    def __init__(self, cache_path: Path, *, client: httpx.AsyncClient | None = None) -> None:
        self._cache_path = cache_path
        self._client = client

    @abstractmethod
    def parse(self, raw: dict, when: datetime) -> list[ModelFacts]:
        """The facts in a payload fetched at *when*."""

    async def load(self) -> list[ModelFacts]:
        """Return the catalog's facts, fetching only when the cached copy is a day old.

        Never raises: a source outage falls back to the cache, and no cache at
        all simply contributes no facts.
        """
        now = datetime.now(UTC)
        cached = self._read_cache()
        if cached is not None and not self._is_stale(cached[1], now):
            return self.parse(*cached)
        try:
            raw = await self._fetch()
        except Exception as exc:
            if cached is None:
                logger.warning("%s catalog unavailable and not cached (%s) - continuing without it", self.name, exc)
                return []
            logger.info("%s catalog fetch failed (%s) - using the cached copy from %s", self.name, exc, cached[1])
            return self.parse(*cached)
        self._write_cache(raw)
        return self.parse(raw, now)

    async def _fetch(self) -> dict:
        client = self._client or httpx.AsyncClient(timeout=_FETCH_TIMEOUT_SECONDS, follow_redirects=True)
        try:
            response = await client.get(self.url)
            response.raise_for_status()
            raw = response.json()
        finally:
            if self._client is None:
                await client.aclose()
        if not isinstance(raw, dict):
            raise ValueError(f"expected a JSON object, got {type(raw).__name__}")
        return raw

    @staticmethod
    def _is_stale(fetched_at: datetime, now: datetime) -> bool:
        """True when a copy fetched at *fetched_at* is old enough to refetch.

        Asked of the *cache file's* age, not of this object's memory of its own
        fetches: the cache outlives the process that wrote it, and comparing
        against in-process state made every restart re-download ~2MB it already
        had on disk.
        """
        return now - fetched_at >= REFRESH_INTERVAL

    def _read_cache(self) -> tuple[dict, datetime] | None:
        try:
            if not self._cache_path.exists():
                return None
            raw = json.loads(self._cache_path.read_text(encoding="utf-8"))
            when = datetime.fromtimestamp(self._cache_path.stat().st_mtime, tz=UTC)
            return (raw, when) if isinstance(raw, dict) else None
        except Exception:
            logger.warning("%s cache at %s is unreadable - ignoring it", self.name, self._cache_path, exc_info=True)
            return None

    def _write_cache(self, raw: dict) -> None:
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(raw), encoding="utf-8")
            tmp.replace(self._cache_path)
        except OSError as exc:
            logger.warning("Could not cache the %s catalog to %s: %s", self.name, self._cache_path, exc)
