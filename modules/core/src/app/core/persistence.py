"""SQLite persistence for thread records."""

import uuid
from datetime import datetime, timezone

import aiosqlite
from pydantic import BaseModel, Field


class Thread(BaseModel):
    """A persisted thread record."""

    UUID: str = Field(default_factory=lambda: str(uuid.uuid4()))
    status: str = "pending"
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ThreadRepository:
    """Async CRUD over the `threads` table. Callers must `close()` it."""

    def __init__(self, db_path: str = "threads.db"):
        self.db_path = db_path
        self._connection: aiosqlite.Connection | None = None

    async def _get_connection(self) -> aiosqlite.Connection:
        """Return the cached connection, opening it and the schema on first use."""
        if self._connection is not None:
            return self._connection

        connection = await aiosqlite.connect(self.db_path)
        try:
            await connection.execute(
                """
                CREATE TABLE IF NOT EXISTS threads (
                    uuid TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            await connection.commit()
        except BaseException:
            await connection.close()
            self._connection = None
            raise

        self._connection = connection
        return connection

    async def close(self) -> None:
        """Close the connection, if one is open."""
        if self._connection is not None:
            await self._connection.close()
            self._connection = None

    async def create(self, uuid: str | None = None) -> Thread:
        """Insert a new thread, keyed to `uuid` when one is supplied."""
        thread = Thread() if uuid is None else Thread(UUID=uuid)
        connection = await self._get_connection()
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
            # The open transaction holds the write lock until it is rolled back.
            await connection.rollback()
            raise
        return thread

    async def read(self, uuid: str) -> Thread | None:
        """Return the thread with this UUID, or None."""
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
        """Write the status and a refreshed `updated_at`. A missing row is a no-op."""
        thread.updated_at = datetime.now(timezone.utc)
        connection = await self._get_connection()
        await connection.execute(
            "UPDATE threads SET status = ?, updated_at = ? WHERE uuid = ?",
            (thread.status, thread.updated_at.isoformat(), thread.UUID),
        )
        await connection.commit()
        return thread

    async def delete(self, uuid: str) -> None:
        """Delete the thread with this UUID."""
        connection = await self._get_connection()
        await connection.execute("DELETE FROM threads WHERE uuid = ?", (uuid,))
        await connection.commit()
