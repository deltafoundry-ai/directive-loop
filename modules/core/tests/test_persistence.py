import asyncio
import sqlite3
import uuid

import pytest

from app.core import persistence
from app.core.persistence import Thread, ThreadRepository

SUPPLIED_UUID = "11111111-2222-3333-4444-555555555555"


async def test_crud_lifecycle():
    repo = ThreadRepository(db_path=":memory:")
    try:
        thread = await repo.create()
        assert await repo.read(thread.UUID) == thread

        thread.status = "running"
        await repo.update(thread)
        assert (await repo.read(thread.UUID)).status == "running"

        await repo.delete(thread.UUID)
        assert await repo.read(thread.UUID) is None
    finally:
        await repo.close()


async def test_read_absent_uuid_returns_none():
    repo = ThreadRepository(db_path=":memory:")
    try:
        assert await repo.read(SUPPLIED_UUID) is None
    finally:
        await repo.close()


async def test_update_of_a_missing_uuid_is_a_silent_no_op():
    repo = ThreadRepository(db_path=":memory:")
    try:
        missing = Thread(UUID=SUPPLIED_UUID, status="running")
        await repo.update(missing)
        assert await repo.read(SUPPLIED_UUID) is None
    finally:
        await repo.close()


async def test_zero_argument_create_returns_a_pending_thread_with_a_canonical_uuid():
    repo = ThreadRepository(db_path=":memory:")
    try:
        thread = await repo.create()
        assert thread.status == "pending"
        assert str(uuid.UUID(thread.UUID)) == thread.UUID
    finally:
        await repo.close()


async def test_supplied_uuid_is_inserted_and_visible_to_a_second_repository(tmp_path):
    repo1 = ThreadRepository(db_path=tmp_path / "threads.db")
    repo2 = ThreadRepository(db_path=tmp_path / "threads.db")
    try:
        created = await repo1.create(uuid=SUPPLIED_UUID)
        assert created.UUID == SUPPLIED_UUID
        assert await repo2.read(SUPPLIED_UUID) == created
    finally:
        await repo1.close()
        await repo2.close()


async def test_duplicate_supplied_uuid_raises_integrity_error():
    repo = ThreadRepository(db_path=":memory:")
    try:
        await repo.create(uuid=SUPPLIED_UUID)
        with pytest.raises(sqlite3.IntegrityError):
            await repo.create(uuid=SUPPLIED_UUID)
    finally:
        await repo.close()


async def test_failed_insert_is_rolled_back_and_releases_the_write_lock(tmp_path):
    repo1 = ThreadRepository(db_path=tmp_path / "threads.db")
    repo2 = ThreadRepository(db_path=tmp_path / "threads.db")
    try:
        await repo1.create(uuid=SUPPLIED_UUID)
        with pytest.raises(sqlite3.IntegrityError):
            await repo1.create(uuid=SUPPLIED_UUID)

        thread = await repo2.create()
        assert await repo2.read(thread.UUID) == thread
    finally:
        await repo1.close()
        await repo2.close()


async def test_update_does_not_write_created_at():
    repo = ThreadRepository(db_path=":memory:")
    try:
        thread = await repo.create()
        original = thread.created_at

        thread.created_at = original.replace(year=2000)
        await repo.update(thread)

        assert (await repo.read(thread.UUID)).created_at == original
    finally:
        await repo.close()


async def test_update_changes_status_and_updated_at():
    repo = ThreadRepository(db_path=":memory:")
    try:
        thread = await repo.create()
        updated_at_from_create = thread.updated_at

        thread.status = "completed"
        updated = await repo.update(thread)

        assert updated.status == "completed"
        assert updated.updated_at > updated_at_from_create
        stored = await repo.read(thread.UUID)
        assert stored.status == "completed"
        assert stored.updated_at == updated.updated_at
    finally:
        await repo.close()


async def test_delete_is_committed(tmp_path):
    repo1 = ThreadRepository(db_path=tmp_path / "threads.db")
    repo2 = ThreadRepository(db_path=tmp_path / "threads.db")
    try:
        thread = await repo1.create()
        await repo1.delete(thread.UUID)

        assert await repo2.read(thread.UUID) is None
    finally:
        await repo1.close()
        await repo2.close()


def _fail_first_schema_step(monkeypatch, error: BaseException) -> list:
    """Make the first connection's statements and commit raise ``error``.

    Returns the list of every connection opened afterwards, in order.
    """
    real_connect = persistence.aiosqlite.connect
    opened = []

    async def fail(*args, **kwargs):
        raise error

    def connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        if not opened:
            connection.execute = fail
            connection.executescript = fail
            connection.commit = fail
        opened.append(connection)
        return connection

    monkeypatch.setattr(persistence.aiosqlite, "connect", connect)
    return opened


async def test_a_failed_schema_step_caches_nothing_and_closes(monkeypatch):
    opened = _fail_first_schema_step(
        monkeypatch, sqlite3.OperationalError("schema step failed")
    )
    repo = ThreadRepository(db_path=":memory:")
    try:
        with pytest.raises(sqlite3.OperationalError):
            await repo.create()
        # Through the class: the instance's ``execute`` is the patched one.
        with pytest.raises(ValueError):
            await type(opened[0]).execute(opened[0], "SELECT 1")

        thread = await repo.create()
        assert await repo.read(thread.UUID) == thread
    finally:
        await repo.close()
        for connection in opened:
            await connection.close()


async def test_a_cancelled_schema_step_caches_nothing_and_closes(monkeypatch):
    opened = _fail_first_schema_step(monkeypatch, asyncio.CancelledError())
    repo = ThreadRepository(db_path=":memory:")
    try:
        with pytest.raises(asyncio.CancelledError):
            await repo.create()
        assert repo._connection is None
        with pytest.raises(ValueError):
            await type(opened[0]).execute(opened[0], "SELECT 1")
    finally:
        await repo.close()
        for connection in opened:
            await connection.close()


async def test_close_twice_on_an_opened_repository():
    repo = ThreadRepository(db_path=":memory:")
    try:
        await repo.create()
        await repo.close()
        assert repo._connection is None
        await repo.close()
    finally:
        await repo.close()


async def test_close_on_a_never_opened_repository():
    repo = ThreadRepository(db_path=":memory:")
    try:
        await repo.close()
    finally:
        await repo.close()
