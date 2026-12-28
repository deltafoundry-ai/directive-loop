"""Async SQLite persistence for execution threads."""
import logging
import uuid as uuid_module
from datetime import datetime, timezone

import aiosqlite
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class Thread(BaseModel):
    UUID: str = Field(default_factory=lambda: str(uuid_module.uuid4()))
    status: str = "pending"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ThreadRepository:
    def __init__(self, db_path: str = "threads.db"):
        self.db_path = db_path
        self._connection: aiosqlite.Connection | None = None

    async def _get_connection(self) -> aiosqlite.Connection:
        if self._connection is not None:
            return self._connection
        conn = await aiosqlite.connect(self.db_path)
        try:
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS threads (uuid TEXT PRIMARY KEY, "
                "status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            await conn.commit()
        except BaseException:
            await conn.close()
            self._connection = None
            raise
        self._connection = conn
        return conn

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()
            self._connection = None

    @staticmethod
    def _from_row(row) -> Thread:
        return Thread(
            UUID=row[0],
            status=row[1],
            created_at=datetime.fromisoformat(row[2]),
            updated_at=datetime.fromisoformat(row[3]),
        )

    async def create(self, uuid: str | None = None) -> Thread:
        conn = await self._get_connection()
        thread = Thread() if uuid is None else Thread(UUID=uuid)
        try:
            await conn.execute(
                "INSERT INTO threads (uuid, status, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (
                    thread.UUID,
                    thread.status,
                    thread.created_at.isoformat(),
                    thread.updated_at.isoformat(),
                ),
            )
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
        return thread

    async def read(self, uuid: str) -> Thread | None:
        conn = await self._get_connection()
        async with conn.execute(
            "SELECT uuid, status, created_at, updated_at FROM threads WHERE uuid = ?",
            (uuid,),
        ) as cursor:
            row = await cursor.fetchone()
        return None if row is None else self._from_row(row)

    async def update(self, thread: Thread) -> Thread:
        conn = await self._get_connection()
        thread.updated_at = datetime.now(timezone.utc)
        await conn.execute(
            "UPDATE threads SET status = ?, updated_at = ? WHERE uuid = ?",
            (thread.status, thread.updated_at.isoformat(), thread.UUID),
        )
        await conn.commit()
        return thread

    async def delete(self, uuid: str) -> None:
        conn = await self._get_connection()
        await conn.execute("DELETE FROM threads WHERE uuid = ?", (uuid,))
        await conn.commit()
