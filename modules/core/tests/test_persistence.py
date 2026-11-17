import asyncio
import sqlite3
import uuid as uuid_lib
from datetime import datetime

import pytest

from app.core import persistence
from app.core.persistence import Thread, ThreadRepository


@pytest.fixture
async def repo():
    repository = ThreadRepository(db_path=":memory:")
    try:
        yield repository
    finally:
        await repository.close()


async def test_create_zero_arg_is_pending_with_valid_uuid(repo):
    thread = await repo.create()
    assert thread.status == "pending"
    assert str(uuid_lib.UUID(thread.UUID)) == thread.UUID
    assert isinstance(thread.created_at, datetime)


async def test_crud_roundtrip(repo):
    created = await repo.create()
    read = await repo.read(created.UUID)
    assert read is not None
    assert read.UUID == created.UUID
    assert read.status == "pending"
    assert read.created_at == created.created_at

    read.status = "done"
    await repo.update(read)
    assert (await repo.read(created.UUID)).status == "done"

    await repo.delete(created.UUID)
    assert await repo.read(created.UUID) is None


async def test_read_missing_returns_none(repo):
    assert await repo.read("nope") is None


async def test_create_with_supplied_uuid_inserts_that_uuid(repo):
    thread = await repo.create(uuid="fixed-uuid")
    assert thread.UUID == "fixed-uuid"
    assert thread.status == "pending"
    read = await repo.read("fixed-uuid")
    assert read is not None and read.UUID == "fixed-uuid"


async def test_duplicate_uuid_raises_integrity_error(repo):
    await repo.create(uuid="fixed-uuid")
    with pytest.raises(sqlite3.IntegrityError):
        await repo.create(uuid="fixed-uuid")


async def test_close_is_idempotent_on_fresh_repository():
    repository = ThreadRepository(db_path=":memory:")
    await repository.close()
    await repository.close()
    assert repository._connection is None


async def test_close_after_use_resets_connection():
    repository = ThreadRepository(db_path=":memory:")
    try:
        await repository.create()
        assert repository._connection is not None
    finally:
        await repository.close()
    assert repository._connection is None
    await repository.close()


async def test_update_changes_status_and_updated_at(repo):
    created = await repo.create()
    before = created.updated_at
    await asyncio.sleep(0.01)
    created.status = "running"
    updated = await repo.update(created)
    assert updated.status == "running"
    assert updated.updated_at > before
    read = await repo.read(created.UUID)
    assert read.status == "running"
    assert read.updated_at == updated.updated_at


async def test_update_does_not_write_created_at(repo):
    created = await repo.create()
    original = created.created_at
    created.created_at = datetime.fromisoformat("2001-01-01T00:00:00+00:00")
    await repo.update(created)
    read = await repo.read(created.UUID)
    assert read.created_at == original


async def test_update_nonexistent_uuid_is_silent_noop(repo):
    ghost = Thread(UUID="ghost")
    result = await repo.update(ghost)
    assert result.UUID == "ghost"
    assert await repo.read("ghost") is None


def _install_failing_first_connect(monkeypatch, exc_factory):
    real_connect = persistence.aiosqlite.connect
    opened = []

    async def failing_connect(*args, **kwargs):
        conn = await real_connect(*args, **kwargs)
        if not opened:

            async def boom(*a, **k):
                raise exc_factory()

            conn.execute = boom
            conn.executescript = boom
            conn.commit = boom
        opened.append(conn)
        return conn

    monkeypatch.setattr(persistence.aiosqlite, "connect", failing_connect)
    return opened


async def test_a_failed_schema_step_caches_nothing_and_closes(monkeypatch):
    opened = _install_failing_first_connect(
        monkeypatch, lambda: sqlite3.OperationalError("boom")
    )
    repository = ThreadRepository(db_path=":memory:")
    try:
        with pytest.raises(sqlite3.OperationalError):
            await repository.create()
        assert repository._connection is None
        first = opened[0]
        with pytest.raises(ValueError):
            await type(first).execute(first, "SELECT 1")

        thread = await repository.create()
        assert (await repository.read(thread.UUID)).UUID == thread.UUID
    finally:
        await repository.close()
        for conn in opened:
            await conn.close()


async def test_schema_step_cancelled_error_propagates_and_closes(monkeypatch):
    opened = _install_failing_first_connect(monkeypatch, asyncio.CancelledError)
    repository = ThreadRepository(db_path=":memory:")
    try:
        with pytest.raises(asyncio.CancelledError):
            await repository.create()
        assert repository._connection is None
        first = opened[0]
        with pytest.raises(ValueError):
            await type(first).execute(first, "SELECT 1")
    finally:
        await repository.close()
        for conn in opened:
            await conn.close()


async def test_cross_connection_persistence(tmp_path):
    db_file = str(tmp_path / "threads.db")
    repo1 = ThreadRepository(db_path=db_file)
    try:
        await repo1.create(uuid="fixed-uuid")
    finally:
        await repo1.close()
    repo2 = ThreadRepository(db_path=db_file)
    try:
        thread = await repo2.read("fixed-uuid")
        assert thread is not None
        assert thread.UUID == "fixed-uuid"
        assert thread.status == "pending"
    finally:
        await repo2.close()
