"""SQLite-backed implementation of ContextStore: the context documents in memory.db."""

from __future__ import annotations

import asyncio
from pathlib import Path

from memory.base import ContextStore
from memory.models import ContextDocument
from utils.db import open_db_connection


class SQLiteContextStore(ContextStore):
    """Database-backed context documents."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        # Per-document locks serialise concurrent append() calls, so the
        # read-modify-write inside append is atomic for async callers.
        self._locks: dict[str, asyncio.Lock] = {}
        with open_db_connection(db_path) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS context_documents (document TEXT PRIMARY KEY, content TEXT NOT NULL)"
            )

    async def read(self, document: ContextDocument) -> str:
        return await asyncio.to_thread(self._read_sync, document)

    def _read_sync(self, document: ContextDocument) -> str:
        with open_db_connection(self._db_path) as conn:
            row = conn.execute("SELECT content FROM context_documents WHERE document = ?", (document.value,)).fetchone()
            return str(row[0]) if row else ""

    async def write(self, document: ContextDocument, content: str) -> None:
        await asyncio.to_thread(self._write_sync, document, content)

    def _write_sync(self, document: ContextDocument, content: str) -> None:
        with open_db_connection(self._db_path) as conn:
            conn.execute(
                "INSERT INTO context_documents(document, content) VALUES (?, ?) "
                "ON CONFLICT(document) DO UPDATE SET content=excluded.content",
                (document.value, content),
            )

    async def append(self, document: ContextDocument, delta: str) -> None:
        lock = self._locks.setdefault(document.value, asyncio.Lock())
        async with lock:
            existing = await self.read(document)
            separator = "\n" if existing else ""
            await self.write(document, f"{existing}{separator}{delta}")

    async def delete(self, document: ContextDocument) -> None:
        await asyncio.to_thread(self._delete_sync, document)

    def _delete_sync(self, document: ContextDocument) -> None:
        with open_db_connection(self._db_path) as conn:
            conn.execute("DELETE FROM context_documents WHERE document = ?", (document.value,))
