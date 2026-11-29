import asyncio
import sqlite3
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone

import aiosqlite
import pytest

from app.core import persistence
from app.core.persistence import Thread, ThreadRepository


@pytest.fixture
async def repo() -> AsyncIterator[ThreadRepository]:
    repository = ThreadRepository(db_path=":memory:")
    try:
        yield repository
    finally:
        await repository.close()


async def _is_closed(conn: aiosqlite.Connection) -> bool:
    # Call through the class: the instance's execute may be patched and would fail regardless.
    try:
        await type(conn).execute(conn, "SELECT 1")
    except ValueError:
        return True
    return False


def _patch_first_connection(monkeypatch: pytest.MonkeyPatch, exc: BaseException) -> list:
    real_connect = persistence.aiosqlite.connect
    opened: list[aiosqlite.Connection] = []

    def wrapped_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        if len(opened) == 1:

            async def fail(*_args, **_kwargs):
                raise exc

            conn.execute = fail
            conn.executescript = fail
            conn.commit = fail
        return conn

    monkeypatch.setattr(persistence.aiosqlite, "connect", wrapped_connect)
    return opened


# --- CRUD -------------------------------------------------------------------


async def test_create_produces_pending_thread_with_uuid_and_iso_timestamps(repo) -> None:
    thread = await repo.create()
    assert thread.status == "pending"
    assert isinstance(thread.UUID, str) and thread.UUID
    stored = await repo.read(thread.UUID)
    assert stored is not None
    assert stored.created_at == thread.created_at
    assert stored.updated_at == thread.updated_at
    assert stored.created_at.tzinfo is not None
    conn = await repo._get_connection()
    async with conn.execute(
        "SELECT created_at, updated_at FROM threads WHERE uuid = ?", (thread.UUID,)
    ) as cursor:
        row = await cursor.fetchone()
    assert row == (thread.created_at.isoformat(), thread.updated_at.isoformat())


async def test_zero_arg_create_uses_fresh_uuids(repo) -> None:
    first = await repo.create()
    second = await repo.create()
    assert first.UUID != second.UUID


async def test_create_with_supplied_uuid_inserts_that_uuid(repo) -> None:
    thread = await repo.create(uuid="supplied-uuid")
    assert thread.UUID == "supplied-uuid"
    assert thread.status == "pending"
    stored = await repo.read("supplied-uuid")
    assert stored is not None
    assert stored.UUID == "supplied-uuid"


async def test_read_returns_thread(repo) -> None:
    thread = await repo.create()
    stored = await repo.read(thread.UUID)
    assert isinstance(stored, Thread)
    assert stored == thread


async def test_read_missing_returns_none(repo) -> None:
    assert await repo.read("no-such-uuid") is None


async def test_update_changes_status_and_updated_at(repo) -> None:
    thread = await repo.create()
    before = thread.updated_at
    thread.status = "completed"
    updated = await repo.update(thread)
    assert updated.status == "completed"
    assert updated.updated_at > before
    stored = await repo.read(thread.UUID)
    assert stored is not None
    assert stored.status == "completed"
    assert stored.updated_at == updated.updated_at


async def test_update_does_not_write_created_at(repo) -> None:
    thread = await repo.create()
    original_created_at = thread.created_at
    thread.created_at = original_created_at - timedelta(days=30)
    await repo.update(thread)
    stored = await repo.read(thread.UUID)
    assert stored is not None
    assert stored.created_at == original_created_at


async def test_update_unpersisted_uuid_is_silent_noop(repo) -> None:
    ghost = Thread(UUID="never-persisted", status="running")
    result = await repo.update(ghost)
    assert result is ghost
    assert await repo.read("never-persisted") is None


async def test_delete_removes_thread(repo) -> None:
    thread = await repo.create()
    keep = await repo.create()
    await repo.delete(thread.UUID)
    assert await repo.read(thread.UUID) is None
    assert await repo.read(keep.UUID) is not None


async def test_duplicate_supplied_uuid_raises_integrity_error(repo) -> None:
    await repo.create(uuid="dup")
    with pytest.raises(sqlite3.IntegrityError):
        await repo.create(uuid="dup")
    stored = await repo.read("dup")
    assert stored is not None


# --- Connection lifecycle ---------------------------------------------------


async def test_get_connection_caches_connection(repo) -> None:
    first = await repo._get_connection()
    second = await repo._get_connection()
    assert first is second
    assert repo._connection is first


async def test_a_failed_schema_step_caches_nothing_and_closes(monkeypatch) -> None:
    opened = _patch_first_connection(monkeypatch, sqlite3.OperationalError("schema failed"))
    repository = ThreadRepository(db_path=":memory:")
    try:
        with pytest.raises(sqlite3.OperationalError):
            await repository.create()
        assert repository._connection is None
        assert len(opened) == 1
        assert await _is_closed(opened[0])

        thread = await repository.create()
        assert await repository.read(thread.UUID) == thread
        assert len(opened) == 2
        assert repository._connection is opened[1]
    finally:
        await repository.close()
        for conn in opened:
            if not await _is_closed(conn):
                await type(conn).close(conn)


async def test_a_cancelled_schema_step_propagates_and_caches_nothing(monkeypatch) -> None:
    opened = _patch_first_connection(monkeypatch, asyncio.CancelledError())
    repository = ThreadRepository(db_path=":memory:")
    try:
        with pytest.raises(asyncio.CancelledError):
            await repository.create()
        assert repository._connection is None
        assert len(opened) == 1
        assert await _is_closed(opened[0])
    finally:
        await repository.close()
        for conn in opened:
            if not await _is_closed(conn):
                await type(conn).close(conn)


async def test_close_without_operations_is_noop() -> None:
    repository = ThreadRepository(db_path=":memory:")
    try:
        await repository.close()
        assert repository._connection is None
    finally:
        await repository.close()


async def test_close_twice_after_operations() -> None:
    repository = ThreadRepository(db_path=":memory:")
    try:
        await repository.create()
        conn = repository._connection
        assert conn is not None
        await repository.close()
        assert repository._connection is None
        assert await _is_closed(conn)
        await repository.close()
    finally:
        await repository.close()


async def test_supplied_uuid_is_readable_from_second_repository(tmp_path) -> None:
    db_path = str(tmp_path / "threads.db")
    repo1 = ThreadRepository(db_path=db_path)
    try:
        created = await repo1.create(uuid="fixed-uuid")
        assert created.UUID == "fixed-uuid"
    finally:
        await repo1.close()

    repo2 = ThreadRepository(db_path=db_path)
    try:
        stored = await repo2.read("fixed-uuid")
        assert stored is not None
        assert stored.UUID == "fixed-uuid"
        assert stored.status == "pending"
        assert stored.created_at == created.created_at
    finally:
        await repo2.close()


def test_thread_defaults() -> None:
    thread = Thread()
    assert thread.status == "pending"
    assert isinstance(thread.UUID, str)
    assert thread.created_at.tzinfo == timezone.utc
    assert isinstance(thread.updated_at, datetime)
