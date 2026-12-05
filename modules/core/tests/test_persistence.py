import asyncio
import sqlite3
import uuid as uuid_module
from datetime import datetime

import pytest

from app.core import persistence
from app.core.persistence import Thread, ThreadRepository
from app.core.utils import resolve_blueprints_dir, resolve_project_root


@pytest.fixture
async def repo():
    r = ThreadRepository(db_path=":memory:")
    try:
        yield r
    finally:
        await r.close()


async def test_zero_arg_create_returns_pending_canonical_uuid(repo):
    t = await repo.create()
    assert t.status == "pending"
    assert str(uuid_module.UUID(t.UUID)) == t.UUID


async def test_crud_roundtrip(repo):
    t = await repo.create()
    got = await repo.read(t.UUID)
    assert got == t
    assert isinstance(got.created_at, datetime)
    t.status = "done"
    await repo.update(t)
    assert (await repo.read(t.UUID)).status == "done"
    await repo.delete(t.UUID)
    assert await repo.read(t.UUID) is None


async def test_read_missing_returns_none(repo):
    assert await repo.read("nope") is None


async def test_create_with_supplied_uuid(repo):
    t = await repo.create(uuid="abc")
    assert t.UUID == "abc"
    assert (await repo.read("abc")).UUID == "abc"


async def test_duplicate_uuid_raises_integrity_error(repo):
    await repo.create(uuid="test-uuid")
    with pytest.raises(sqlite3.IntegrityError):
        await repo.create(uuid="test-uuid")


async def test_cross_connection_visibility(tmp_path):
    db = str(tmp_path / "threads.db")
    r1 = ThreadRepository(db_path=db)
    r2 = ThreadRepository(db_path=db)
    try:
        await r1.create(uuid="fixed-uuid")
        got = await r2.read("fixed-uuid")
        assert got is not None and got.UUID == "fixed-uuid"
    finally:
        await r1.close()
        await r2.close()


async def test_update_changes_status_and_updated_at(repo):
    t = await repo.create()
    before = t.updated_at
    t.status = "running"
    updated = await repo.update(t)
    assert updated.status == "running"
    assert updated.updated_at > before
    stored = await repo.read(t.UUID)
    assert stored.status == "running"
    assert stored.updated_at == updated.updated_at


async def test_update_does_not_write_created_at(repo):
    t = await repo.create()
    original = t.created_at
    t.created_at = datetime(2000, 1, 1, tzinfo=original.tzinfo)
    await repo.update(t)
    assert (await repo.read(t.UUID)).created_at == original


async def test_update_missing_uuid_is_silent_noop(repo):
    ghost = Thread(UUID="ghost")
    returned = await repo.update(ghost)
    assert returned is ghost
    assert await repo.read("ghost") is None


async def test_close_is_idempotent_and_safe_when_unused():
    r = ThreadRepository(db_path=":memory:")
    await r.close()
    await r.close()
    await r.create()
    await r.close()
    assert r._connection is None


def _install_failing_connect(monkeypatch, exc_factory, opened):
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


async def test_a_failed_schema_step_caches_nothing_and_closes(monkeypatch):
    opened = []
    _install_failing_connect(monkeypatch, lambda: sqlite3.OperationalError("boom"), opened)
    r = ThreadRepository(db_path=":memory:")
    try:
        with pytest.raises(sqlite3.OperationalError):
            await r.create()
        assert r._connection is None
        with pytest.raises(ValueError):
            await type(opened[0]).execute(opened[0], "SELECT 1")
        t = await r.create()
        assert (await r.read(t.UUID)).UUID == t.UUID
    finally:
        await r.close()
        for conn in opened:
            await conn.close()


async def test_a_cancelled_schema_step_caches_nothing_and_closes(monkeypatch):
    opened = []
    _install_failing_connect(monkeypatch, asyncio.CancelledError, opened)
    r = ThreadRepository(db_path=":memory:")
    try:
        with pytest.raises(asyncio.CancelledError):
            await r.create()
        assert r._connection is None
        with pytest.raises(ValueError):
            await type(opened[0]).execute(opened[0], "SELECT 1")
    finally:
        await r.close()
        for conn in opened:
            await conn.close()


def test_resolve_project_root_env_and_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/some/root")
    assert resolve_project_root().as_posix() == "/some/root"
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "")
    monkeypatch.chdir(tmp_path)
    assert resolve_project_root().resolve() == tmp_path.resolve()
    monkeypatch.delenv("DELTA_PROJECT_ROOT")
    assert resolve_project_root().resolve() == tmp_path.resolve()


def test_resolve_blueprints_dir_env_and_fallback(monkeypatch):
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "/bp")
    assert resolve_blueprints_dir().as_posix() == "/bp"
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "")
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/proj")
    assert resolve_blueprints_dir().as_posix() == "/proj/blueprints"
