import asyncio
import sqlite3
import uuid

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


async def test_crud(repo):
    t = await repo.create()
    got = await repo.read(t.UUID)
    assert got is not None and got.UUID == t.UUID and got.status == "pending"
    assert got.created_at == t.created_at
    t.status = "done"
    await repo.update(t)
    assert (await repo.read(t.UUID)).status == "done"
    await repo.delete(t.UUID)
    assert await repo.read(t.UUID) is None


async def test_read_missing_returns_none(repo):
    assert await repo.read("nope") is None


async def test_close_is_idempotent_and_noop_when_unopened():
    r = ThreadRepository(db_path=":memory:")
    await r.close()
    await r.create()
    await r.close()
    await r.close()
    assert r._connection is None


async def test_zero_arg_create_is_pending_with_canonical_uuid(repo):
    t = await repo.create()
    assert t.status == "pending"
    assert str(uuid.UUID(t.UUID)) == t.UUID


async def test_create_with_supplied_uuid(repo):
    t = await repo.create(uuid="abc")
    assert t.UUID == "abc"
    assert (await repo.read("abc")).UUID == "abc"


async def test_update_changes_status_and_updated_at(repo):
    t = await repo.create()
    before = t.updated_at
    await asyncio.sleep(0.01)
    t.status = "running"
    updated = await repo.update(t)
    assert updated.status == "running"
    assert updated.updated_at > before
    got = await repo.read(t.UUID)
    assert got.status == "running"
    assert got.updated_at == updated.updated_at


async def test_update_does_not_change_created_at(repo):
    t = await repo.create()
    original = t.created_at
    t.created_at = original.replace(year=2000)
    await repo.update(t)
    assert (await repo.read(t.UUID)).created_at == original


async def test_update_missing_uuid_is_silent_noop(repo):
    await repo.update(Thread(UUID="ghost"))
    assert await repo.read("ghost") is None


async def test_duplicate_uuid_raises_integrity_error(repo):
    await repo.create(uuid="X")
    with pytest.raises(sqlite3.IntegrityError):
        await repo.create(uuid="X")


async def test_failed_insert_releases_write_lock(tmp_path):
    db = str(tmp_path / "threads.db")
    repo1 = ThreadRepository(db_path=db)
    repo2 = ThreadRepository(db_path=db)
    try:
        await repo1.create(uuid="X")
        with pytest.raises(sqlite3.IntegrityError):
            await repo1.create(uuid="X")
        t = await repo2.create()
        assert t.status == "pending"
    finally:
        await repo1.close()
        await repo2.close()


async def test_cross_connection_persistence(tmp_path):
    db = str(tmp_path / "threads.db")
    repo1 = ThreadRepository(db_path=db)
    repo2 = ThreadRepository(db_path=db)
    try:
        await repo1.create(uuid="fixed-uuid")
        await repo1.close()
        got = await repo2.read("fixed-uuid")
        assert got is not None and got.UUID == "fixed-uuid"
    finally:
        await repo1.close()
        await repo2.close()


def _patch_first_connection(monkeypatch, exc, opened):
    real_connect = aiosqlite.connect

    async def failing(*args, **kwargs):
        raise exc

    async def fake_connect(*args, **kwargs):
        conn = await real_connect(*args, **kwargs)
        opened.append(conn)
        if len(opened) == 1:
            conn.execute = failing
            conn.executescript = failing
            conn.commit = failing
        return conn

    monkeypatch.setattr(persistence.aiosqlite, "connect", fake_connect)


async def test_a_failed_schema_step_caches_nothing_and_closes(monkeypatch):
    opened = []
    _patch_first_connection(monkeypatch, sqlite3.OperationalError("boom"), opened)
    repo = ThreadRepository(db_path=":memory:")
    try:
        with pytest.raises(sqlite3.OperationalError):
            await repo.create()
        assert repo._connection is None
        conn = opened[0]
        with pytest.raises(ValueError):
            await type(conn).execute(conn, "SELECT 1")
        t = await repo.create()
        assert (await repo.read(t.UUID)) is not None
    finally:
        await repo.close()
        for c in opened:
            await c.close()


async def test_cancelled_schema_step_caches_nothing_and_closes(monkeypatch):
    opened = []
    _patch_first_connection(monkeypatch, asyncio.CancelledError(), opened)
    repo = ThreadRepository(db_path=":memory:")
    try:
        with pytest.raises(asyncio.CancelledError):
            await repo.create()
        assert repo._connection is None
        conn = opened[0]
        with pytest.raises(ValueError):
            await type(conn).execute(conn, "SELECT 1")
    finally:
        await repo.close()
        for c in opened:
            await c.close()
