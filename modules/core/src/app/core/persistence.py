"""Asynchronous SQLite persistence for threads."""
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
    """CRUD access to the ``threads`` table.

    The connection is opened and the schema created on first use. Callers
    must ``await close()`` when done.
    """

    def __init__(self, db_path: str = "threads.db"):
        self._db_path = db_path
        self._connection: aiosqlite.Connection | None = None

    async def _get_connection(self) -> aiosqlite.Connection:
        """Return the cached connection, opening and initializing it if needed."""
        if self._connection is None:
            connection = await aiosqlite.connect(self._db_path)
            try:
                await connection.execute(
                    "CREATE TABLE IF NOT EXISTS threads (uuid TEXT PRIMARY KEY, "
                    "status TEXT NOT NULL, created_at TEXT NOT NULL, "
                    "updated_at TEXT NOT NULL)"
                )
                await connection.commit()
            except BaseException:
                # BaseException so that cancellation also closes the connection.
                await connection.close()
                raise
            self._connection = connection
        return self._connection

    async def close(self) -> None:
        """Close the connection if one is open. Safe to call repeatedly."""
        if self._connection is not None:
            await self._connection.close()
            self._connection = None

    async def create(self, uuid: str | None = None) -> Thread:
        """Insert a new thread, under ``uuid`` when one is supplied.

        Raises ``sqlite3.IntegrityError`` if the supplied ``uuid`` exists.
        """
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
            # A failed insert leaves the transaction open, holding the write lock.
            await connection.rollback()
            raise
        return thread

    async def read(self, uuid: str) -> Thread | None:
        """Return the thread with ``uuid``, or ``None`` if there is none."""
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
        """Write ``thread.status`` and refresh ``updated_at``.

        A thread that was never inserted is silently left unwritten.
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
        """Remove the thread with ``uuid``, if present."""
        connection = await self._get_connection()
        await connection.execute("DELETE FROM threads WHERE uuid = ?", (uuid,))
        await connection.commit()
