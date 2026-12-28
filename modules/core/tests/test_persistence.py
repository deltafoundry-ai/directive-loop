import asyncio
import sqlite3
import uuid
from datetime import datetime, timezone

import pytest

from app.core import persistence
from app.core.persistence import ThreadRepository


@pytest.fixture
async def repo():
    repository = ThreadRepository(db_path=":memory:")
    try:
        yield repository
    finally:
        await repository.close()


async def test_crud_round_trip(repo):
    created = await repo.create()

    stored = await repo.read(created.UUID)
    assert stored == created

    stored.status = "running"
    await repo.update(stored)
    assert (await repo.read(created.UUID)).status == "running"

    await repo.delete(created.UUID)
    assert await repo.read(created.UUID) is None


async def test_zero_argument_create_returns_pending_thread_with_canonical_uuid(repo):
    thread = await repo.create()

    assert thread.status == "pending"
    assert str(uuid.UUID(thread.UUID)) == thread.UUID


async def test_supplied_uuid_is_read_by_a_second_repository(tmp_path):
    db_path = str(tmp_path / "threads.db")
    supplied = "11111111-2222-3333-4444-555555555555"
    first = ThreadRepository(db_path=db_path)
    second = ThreadRepository(db_path=db_path)
    try:
        created = await first.create(uuid=supplied)
        stored = await second.read(supplied)

        assert created.UUID == supplied
        assert stored == created
    finally:
        await first.close()
        await second.close()


async def test_duplicate_uuid_raises_integrity_error(repo):
    await repo.create(uuid="duplicate")

    with pytest.raises(sqlite3.IntegrityError):
        await repo.create(uuid="duplicate")


async def test_failed_insert_releases_the_write_lock(tmp_path):
    db_path = str(tmp_path / "threads.db")
    first = ThreadRepository(db_path=db_path)
    second = ThreadRepository(db_path=db_path)
    try:
        await first.create(uuid="duplicate")
        with pytest.raises(sqlite3.IntegrityError):
            await first.create(uuid="duplicate")

        thread = await second.create()

        assert await second.read(thread.UUID) == thread
    finally:
        await first.close()
        await second.close()


def _fail_first_schema_step(monkeypatch, error):
    """Make the first connection raise `error`; return every connection opened."""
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


async def _assert_closed(connection):
    # Through the class: the instance's `execute` is the patched one.
    with pytest.raises(ValueError):
        await type(connection).execute(connection, "SELECT 1")


async def test_a_failed_schema_step_caches_nothing_and_closes(monkeypatch):
    opened = _fail_first_schema_step(monkeypatch, sqlite3.OperationalError("boom"))
    repo = ThreadRepository(db_path=":memory:")
    try:
        with pytest.raises(sqlite3.OperationalError):
            await repo.create()
        await _assert_closed(opened[0])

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
        await _assert_closed(opened[0])
    finally:
        await repo.close()
        for connection in opened:
            await connection.close()


async def test_update_changes_status_and_updated_at(repo):
    thread = await repo.create()
    created_updated_at = thread.updated_at

    thread.status = "completed"
    updated = await repo.update(thread)

    assert updated.status == "completed"
    assert updated.updated_at > created_updated_at
    assert await repo.read(thread.UUID) == updated


async def test_update_does_not_change_stored_created_at(repo):
    thread = await repo.create()
    original = thread.created_at

    thread.created_at = datetime(2000, 1, 1, tzinfo=timezone.utc)
    await repo.update(thread)

    assert (await repo.read(thread.UUID)).created_at == original


async def test_update_of_a_missing_row_is_a_no_op(repo):
    missing = persistence.Thread()

    assert await repo.update(missing) is missing
    assert await repo.read(missing.UUID) is None


async def test_delete_is_visible_to_a_second_repository(tmp_path):
    db_path = str(tmp_path / "threads.db")
    first = ThreadRepository(db_path=db_path)
    second = ThreadRepository(db_path=db_path)
    try:
        thread = await first.create()
        assert await second.read(thread.UUID) == thread

        await first.delete(thread.UUID)

        assert await second.read(thread.UUID) is None
    finally:
        await first.close()
        await second.close()


async def test_close_is_a_no_op_on_an_unused_repository():
    repo = ThreadRepository(db_path=":memory:")
    try:
        await repo.close()
        await repo.close()
        assert repo._connection is None
    finally:
        await repo.close()
