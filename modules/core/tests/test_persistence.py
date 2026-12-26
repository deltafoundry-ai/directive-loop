import asyncio
import sqlite3
import uuid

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


async def test_zero_arg_create_is_pending_with_canonical_uuid(repo):
    t = await repo.create()
    assert t.status == "pending"
    assert str(uuid.UUID(t.UUID)) == t.UUID


async def test_create_and_read_roundtrip(repo):
    t = await repo.create()
    got = await repo.read(t.UUID)
    assert got == t


async def test_read_missing_returns_none(repo):
    assert await repo.read("nope") is None


async def test_create_with_supplied_uuid(repo):
    t = await repo.create(uuid="custom-id")
    assert t.UUID == "custom-id"
    assert (await repo.read("custom-id")).UUID == "custom-id"


async def test_duplicate_supplied_uuid_raises_integrity_error(repo):
    await repo.create(uuid="X")
    with pytest.raises(sqlite3.IntegrityError):
        await repo.create(uuid="X")


async def test_update_changes_status_and_updated_at(repo):
    t = await repo.create()
    created_updated_at = t.updated_at
    created_at = t.created_at
    await asyncio.sleep(0.01)
    t.status = "running"
    updated = await repo.update(t)
    assert updated.status == "running"
    assert updated.updated_at > created_updated_at
    got = await repo.read(t.UUID)
    assert got.status == "running"
    assert got.updated_at == updated.updated_at
    assert got.created_at == created_at


async def test_update_unknown_uuid_is_silent_noop(repo):
    ghost = Thread(UUID="ghost")
    await repo.update(ghost)
    assert await repo.read("ghost") is None


async def test_delete(repo):
    t = await repo.create()
    await repo.delete(t.UUID)
    assert await repo.read(t.UUID) is None
    await repo.delete(t.UUID)  # deleting a missing row is fine


async def test_close_on_unopened_repo_is_idempotent_noop():
    r = ThreadRepository(db_path=":memory:")
    await r.close()
    await r.close()
    assert r._connection is None


async def test_close_resets_connection_and_reopens_lazily():
    r = ThreadRepository(db_path=":memory:")
    try:
        await r.create()
        assert r._connection is not None
        await r.close()
        assert r._connection is None
        await r.create()  # schema re-initialized on fresh in-memory db
    finally:
        await r.close()


async def test_cross_connection_persistence(tmp_path):
    db = str(tmp_path / "threads.db")
    a = ThreadRepository(db_path=db)
    b = ThreadRepository(db_path=db)
    try:
        await a.create(uuid="shared")
        got = await b.read("shared")
        assert got is not None and got.UUID == "shared"
    finally:
        await a.close()
        await b.close()


def _patch_first_connection(monkeypatch, exc_factory, opened):
    real_connect = persistence.aiosqlite.connect

    async def fake_connect(*args, **kwargs):
        conn = await real_connect(*args, **kwargs)
        opened.append(conn)
        if len(opened) == 1:
            async def boom(*a, **k):
                raise exc_factory()

            conn.execute = boom
            conn.executescript = boom
            conn.commit = boom
        return conn

    monkeypatch.setattr(persistence.aiosqlite, "connect", fake_connect)


async def _assert_closed(conn):
    with pytest.raises(ValueError):
        await type(conn).execute(conn, "SELECT 1")


async def test_a_failed_schema_step_caches_nothing_and_closes(monkeypatch):
    opened = []
    _patch_first_connection(
        monkeypatch, lambda: sqlite3.OperationalError("boom"), opened
    )
    r = ThreadRepository(db_path=":memory:")
    try:
        with pytest.raises(sqlite3.OperationalError):
            await r.create()
        assert r._connection is None
        await _assert_closed(opened[0])
        t = await r.create()
        assert await r.read(t.UUID) is not None
    finally:
        await r.close()
        for c in opened:
            try:
                await c.close()
            except Exception:
                pass


async def test_a_cancelled_schema_step_caches_nothing_and_closes(monkeypatch):
    opened = []
    _patch_first_connection(monkeypatch, asyncio.CancelledError, opened)
    r = ThreadRepository(db_path=":memory:")
    try:
        with pytest.raises(asyncio.CancelledError):
            await r.create()
        assert r._connection is None
        await _assert_closed(opened[0])
    finally:
        await r.close()
        for c in opened:
            try:
                await c.close()
            except Exception:
                pass
