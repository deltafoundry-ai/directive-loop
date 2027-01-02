"""Async SQLite persistence for threads."""

import uuid
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite
from pydantic import BaseModel, Field


class Thread(BaseModel):
    """One persisted thread."""

    UUID: str = Field(default_factory=lambda: str(uuid.uuid4()))
    status: str = "pending"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ThreadRepository:
    """CRUD access to the ``threads`` table over one lazily opened connection."""

    def __init__(self, db_path: str | Path = "threads.db") -> None:
        self.db_path = db_path
        self._connection: aiosqlite.Connection | None = None

    async def _get_connection(self) -> aiosqlite.Connection:
        """Return the cached connection, opening it and creating the schema first."""
        if self._connection is None:
            connection = await aiosqlite.connect(self.db_path)
            try:
                await connection.execute(
                    "CREATE TABLE IF NOT EXISTS threads ("
                    "uuid TEXT PRIMARY KEY, "
                    "status TEXT NOT NULL, "
                    "created_at TEXT NOT NULL, "
                    "updated_at TEXT NOT NULL)"
                )
                await connection.commit()
            except BaseException:
                await connection.close()
                raise
            self._connection = connection
        return self._connection

    async def create(self, uuid: str | None = None) -> Thread:
        """Insert a pending thread, under ``uuid`` when one is supplied.

        Raises ``sqlite3.IntegrityError`` if the UUID already exists.
        """
        connection = await self._get_connection()
        thread = Thread() if uuid is None else Thread(UUID=uuid)
        try:
            await connection.execute(
                "INSERT INTO threads (uuid, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (
                    thread.UUID,
                    thread.status,
                    thread.created_at.isoformat(),
                    thread.updated_at.isoformat(),
                ),
            )
            await connection.commit()
        except BaseException:
            # The open transaction would otherwise keep the write lock.
            await connection.rollback()
            raise
        return thread

    async def read(self, uuid: str) -> Thread | None:
        """Return the thread stored under ``uuid``, or ``None``."""
        connection = await self._get_connection()
        async with connection.execute(
            "SELECT uuid, status, created_at, updated_at FROM threads WHERE uuid = ?",
            (uuid,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return Thread(
            UUID=row[0],
            status=row[1],
            created_at=datetime.fromisoformat(row[2]),
            updated_at=datetime.fromisoformat(row[3]),
        )

    async def update(self, thread: Thread) -> Thread:
        """Write the thread's status and a refreshed ``updated_at``.

        A UUID with no row is a silent no-op.
        """
        connection = await self._get_connection()
        thread.updated_at = datetime.now(timezone.utc)
        await connection.execute(
            "UPDATE threads SET status = ?, updated_at = ? WHERE uuid = ?",
            (thread.status, thread.updated_at.isoformat(), thread.UUID),
        )
        await connection.commit()
        return thread

    async def delete(self, uuid: str) -> None:
        """Delete the thread stored under ``uuid``."""
        connection = await self._get_connection()
        await connection.execute("DELETE FROM threads WHERE uuid = ?", (uuid,))
        await connection.commit()

    async def close(self) -> None:
        """Close the connection if one is open; safe to call repeatedly."""
        if self._connection is not None:
            await self._connection.close()
            self._connection = None
