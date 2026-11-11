import asyncio
import sqlite3
import uuid as uuid_lib
from datetime import timedelta

import aiosqlite
import pytest

from app.core import persistence
from app.core.persistence import Thread, ThreadRepository


@pytest.fixture
async def repo():
    r = ThreadRepository(db_path=":memory:")
    try:
        yield r
    finally:
        await r.close()


async def test_crud_lifecycle(repo):
    created = await repo.create()
    read = await repo.read(created.UUID)
    assert read is not None
    assert read.UUID == created.UUID
    assert read.created_at == created.created_at

    read.status = "running"
    await repo.update(read)
    assert (await repo.read(created.UUID)).status == "running"

    await repo.delete(created.UUID)
    assert await repo.read(created.UUID) is None


async def test_zero_arg_create_is_pending_with_valid_uuid(repo):
    thread = await repo.create()
    assert thread.status == "pending"
    assert str(uuid_lib.UUID(thread.UUID)) == thread.UUID


async def test_supplied_uuid_create(repo):
    thread = await repo.create(uuid="custom-uuid")
    assert thread.UUID == "custom-uuid"
    assert thread.status == "pending"
    read = await repo.read("custom-uuid")
    assert read is not None and read.UUID == "custom-uuid"


async def test_duplicate_supplied_uuid_raises_integrity_error(repo):
    await repo.create(uuid="dup")
    with pytest.raises(sqlite3.IntegrityError):
        await repo.create(uuid="dup")


async def test_supplied_uuid_visible_to_second_repository(tmp_path):
    db = str(tmp_path / "threads.db")
    first = ThreadRepository(db_path=db)
    second = ThreadRepository(db_path=db)
    try:
        await first.create(uuid="shared-uuid")
        read = await second.read("shared-uuid")
        assert read is not None
        assert read.UUID == "shared-uuid"
        assert read.status == "pending"
    finally:
        await first.close()
        await second.close()


async def test_update_changes_status_and_updated_at(repo):
    created = await repo.create()
    before = created.updated_at
    created.status = "completed"
    updated = await repo.update(created)
    assert updated.status == "completed"
    assert updated.updated_at > before
    read = await repo.read(created.UUID)
    assert read.status == "completed"
    assert read.updated_at == updated.updated_at


async def test_created_at_is_immutable_on_update(repo):
    created = await repo.create()
    original = created.created_at
    created.created_at = original + timedelta(days=30)
    created.status = "running"
    await repo.update(created)
    read = await repo.read(created.UUID)
    assert read.created_at == original
    assert read.status == "running"


async def test_update_nonexistent_uuid_is_silent_noop(repo):
    ghost = Thread(UUID="ghost")
    result = await repo.update(ghost)
    assert result.UUID == "ghost"
    assert await repo.read("ghost") is None


async def test_close_is_idempotent():
    repo = ThreadRepository(db_path=":memory:")
    assert repo._connection is None
    await repo.close()
    await repo.create()
    assert repo._connection is not None
    await repo.close()
    assert repo._connection is None
    await repo.close()


def _install_failing_connect(monkeypatch, exc_factory):
    """Wrap aiosqlite.connect so the FIRST connection's schema calls raise."""
    real_connect = aiosqlite.connect
    opened: list[aiosqlite.Connection] = []

    async def fake_connect(*args, **kwargs):
        conn = await real_connect(*args, **kwargs)
        if not opened:

            async def boom(*a, **k):
                raise exc_factory()

            conn.execute = boom
            conn.executescript = boom
            conn.commit = boom
        opened.append(conn)
        return conn

    monkeypatch.setattr(persistence.aiosqlite, "connect", fake_connect)
    return opened


async def test_a_failed_schema_step_caches_nothing_and_closes(monkeypatch):
    opened = _install_failing_connect(
        monkeypatch, lambda: sqlite3.OperationalError("schema failure")
    )
    repo = ThreadRepository(db_path=":memory:")
    try:
        with pytest.raises(sqlite3.OperationalError):
            await repo.create()
        assert repo._connection is None
        assert len(opened) == 1
        failed = opened[0]
        with pytest.raises(ValueError):
            await type(failed).execute(failed, "SELECT 1")

        thread = await repo.create()
        assert repo._connection is not None
        read = await repo.read(thread.UUID)
        assert read is not None and read.UUID == thread.UUID
    finally:
        await repo.close()
        for conn in opened:
            try:
                await conn.close()
            except Exception:
                pass


async def test_cancelled_schema_step_caches_nothing_and_closes(monkeypatch):
    opened = _install_failing_connect(monkeypatch, asyncio.CancelledError)
    repo = ThreadRepository(db_path=":memory:")
    try:
        with pytest.raises(asyncio.CancelledError):
            await repo.create()
        assert repo._connection is None
        assert len(opened) == 1
        failed = opened[0]
        with pytest.raises(ValueError):
            await type(failed).execute(failed, "SELECT 1")
    finally:
        await repo.close()
        for conn in opened:
            try:
                await conn.close()
            except Exception:
                pass
