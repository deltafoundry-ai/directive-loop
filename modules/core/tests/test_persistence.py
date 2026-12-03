import asyncio
import sqlite3
import uuid as uuid_module
from unittest.mock import patch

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


async def test_no_connection_at_init_and_close_is_noop():
    r = ThreadRepository(db_path=":memory:")
    assert r._connection is None
    await r.close()
    await r.close()
    assert r._connection is None


async def test_zero_arg_create_is_pending_with_canonical_uuid(repo):
    t = await repo.create()
    assert t.status == "pending"
    assert str(uuid_module.UUID(t.UUID)) == t.UUID


async def test_crud_cycle(repo):
    t = await repo.create()
    read = await repo.read(t.UUID)
    assert read is not None
    assert read.UUID == t.UUID
    assert read.status == "pending"
    assert read.created_at == t.created_at

    t.status = "done"
    await repo.update(t)
    assert (await repo.read(t.UUID)).status == "done"

    await repo.delete(t.UUID)
    assert await repo.read(t.UUID) is None


async def test_read_missing_returns_none(repo):
    assert await repo.read("nope") is None


async def test_update_missing_is_silent_noop(repo):
    ghost = Thread(UUID="ghost")
    result = await repo.update(ghost)
    assert result is ghost
    assert await repo.read("ghost") is None


async def test_create_with_supplied_uuid(repo):
    t = await repo.create(uuid="fixed-id")
    assert t.UUID == "fixed-id"
    assert t.status == "pending"
    assert (await repo.read("fixed-id")).UUID == "fixed-id"


async def test_duplicate_supplied_uuid_raises_integrity_error(repo):
    await repo.create(uuid="fixed-id")
    with pytest.raises(sqlite3.IntegrityError):
        await repo.create(uuid="fixed-id")


async def test_update_changes_status_and_updated_at(repo):
    t = await repo.create()
    created_updated_at = t.updated_at
    t.status = "running"
    returned = await repo.update(t)
    assert returned.status == "running"
    assert returned.updated_at > created_updated_at
    stored = await repo.read(t.UUID)
    assert stored.status == "running"
    assert stored.updated_at == returned.updated_at


async def test_update_does_not_write_created_at(repo):
    t = await repo.create()
    original = t.created_at
    t.created_at = original.replace(year=original.year - 5)
    t.status = "changed"
    await repo.update(t)
    stored = await repo.read(t.UUID)
    assert stored.created_at == original
    assert stored.status == "changed"


def _failing_connect(real_connect, opened, exc):
    """Wrap aiosqlite.connect so the FIRST connection's schema steps raise `exc`."""

    async def connect(*args, **kwargs):
        conn = await real_connect(*args, **kwargs)
        opened.append(conn)
        if len(opened) == 1:

            async def boom(*a, **k):
                raise exc

            conn.execute = boom
            conn.executescript = boom
            conn.commit = boom
        return conn

    return connect


async def test_a_failed_schema_step_caches_nothing_and_closes():
    opened = []
    repo = ThreadRepository(db_path=":memory:")
    real_connect = aiosqlite.connect
    try:
        with patch.object(
            persistence.aiosqlite,
            "connect",
            _failing_connect(real_connect, opened, sqlite3.OperationalError("boom")),
        ):
            with pytest.raises(sqlite3.OperationalError):
                await repo.create()
            assert repo._connection is None
            with pytest.raises(ValueError):
                await type(opened[0]).execute(opened[0], "SELECT 1")

            t = await repo.create()
            assert (await repo.read(t.UUID)).UUID == t.UUID
    finally:
        await repo.close()
        for c in opened:
            try:
                await c.close()
            except Exception:
                pass


async def test_cancelled_schema_step_propagates_and_closes():
    opened = []
    repo = ThreadRepository(db_path=":memory:")
    real_connect = aiosqlite.connect
    try:
        with patch.object(
            persistence.aiosqlite,
            "connect",
            _failing_connect(real_connect, opened, asyncio.CancelledError()),
        ):
            with pytest.raises(asyncio.CancelledError):
                await repo.create()
            assert repo._connection is None
            with pytest.raises(ValueError):
                await type(opened[0]).execute(opened[0], "SELECT 1")
    finally:
        await repo.close()
        for c in opened:
            try:
                await c.close()
            except Exception:
                pass


async def test_cross_connection_persistence(tmp_path):
    db = str(tmp_path / "threads.db")
    first = ThreadRepository(db_path=db)
    try:
        await first.create(uuid="shared-id")
    finally:
        await first.close()
    second = ThreadRepository(db_path=db)
    try:
        found = await second.read("shared-id")
        assert found is not None
        assert found.UUID == "shared-id"
        assert found.status == "pending"
    finally:
        await second.close()
