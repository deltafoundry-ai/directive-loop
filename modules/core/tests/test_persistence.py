"""Tests for the thread persistence layer."""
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


def _break_first_connection(monkeypatch, methods, error):
    """Make ``methods`` of the first opened connection raise ``error``.

    Returns the list that collects every connection opened.
    """
    real_connect = persistence.aiosqlite.connect
    opened = []

    async def fail(*args, **kwargs):
        raise error

    async def connect(*args, **kwargs):
        connection = await real_connect(*args, **kwargs)
        if not opened:
            for method in methods:
                setattr(connection, method, fail)
        opened.append(connection)
        return connection

    monkeypatch.setattr(persistence.aiosqlite, "connect", connect)
    return opened


async def _assert_closed(connection):
    # Called through the class: the instance attribute may be the patched one.
    with pytest.raises(ValueError):
        await type(connection).execute(connection, "SELECT 1")


async def _close_all(repository, connections):
    await repository.close()
    for connection in connections:
        await type(connection).close(connection)


async def test_create_without_arguments_is_pending_with_canonical_uuid(repo):
    thread = await repo.create()

    assert thread.status == "pending"
    assert str(uuid.UUID(thread.UUID)) == thread.UUID


async def test_create_keys_the_row_to_a_supplied_uuid(repo):
    thread = await repo.create(uuid="fixed-uuid")

    assert thread.UUID == "fixed-uuid"
    assert await repo.read("fixed-uuid") == thread


async def test_read_round_trips_a_created_thread(repo):
    thread = await repo.create()

    stored = await repo.read(thread.UUID)

    assert stored == thread
    assert stored.created_at.tzinfo is not None


async def test_read_of_a_missing_uuid_returns_none(repo):
    assert await repo.read("missing") is None


async def test_duplicate_uuid_is_rejected_and_leaves_the_row(repo):
    original = await repo.create(uuid="dup")

    with pytest.raises(sqlite3.IntegrityError):
        await repo.create(uuid="dup")

    assert repo._connection.in_transaction is False
    assert await repo.read("dup") == original


async def test_update_changes_status_and_updated_at(repo):
    thread = await repo.create()
    before = thread.updated_at
    thread.status = "completed"

    updated = await repo.update(thread)
    stored = await repo.read(thread.UUID)

    assert updated.status == "completed"
    assert updated.updated_at > before
    assert stored.status == "completed"
    assert stored.updated_at == updated.updated_at


async def test_update_does_not_write_created_at(repo):
    thread = await repo.create()
    original = thread.created_at
    thread.created_at = datetime(2000, 1, 1, tzinfo=timezone.utc)

    await repo.update(thread)

    assert (await repo.read(thread.UUID)).created_at == original


async def test_update_of_a_missing_thread_is_a_silent_no_op(repo):
    thread = persistence.Thread(UUID="never-inserted")

    assert await repo.update(thread) is thread
    assert await repo.read("never-inserted") is None


async def test_delete_removes_the_record(repo):
    thread = await repo.create()
    other = await repo.create()

    await repo.delete(thread.UUID)

    assert await repo.read(thread.UUID) is None
    assert await repo.read(other.UUID) == other


async def test_close_on_a_never_opened_repository_is_a_no_op():
    repository = ThreadRepository(db_path=":memory:")
    try:
        await repository.close()
        await repository.close()
        assert repository._connection is None
    finally:
        await repository.close()


async def test_close_terminates_the_connection():
    repository = ThreadRepository(db_path=":memory:")
    try:
        await repository.create()
        connection = repository._connection

        await repository.close()

        assert repository._connection is None
        await _assert_closed(connection)
    finally:
        await repository.close()


async def test_a_created_thread_persists_across_connections(tmp_path):
    db_path = str(tmp_path / "threads.db")
    first = ThreadRepository(db_path=db_path)
    second = ThreadRepository(db_path=db_path)
    try:
        created = await first.create(uuid="fixed-uuid")
        await first.close()

        assert await second.read("fixed-uuid") == created
    finally:
        await first.close()
        await second.close()


async def test_a_failed_schema_step_caches_nothing_and_closes(monkeypatch):
    opened = _break_first_connection(
        monkeypatch,
        ("execute", "executescript", "commit"),
        sqlite3.OperationalError("schema step failed"),
    )
    repository = ThreadRepository(db_path=":memory:")
    try:
        with pytest.raises(sqlite3.OperationalError, match="schema step failed"):
            await repository.create()

        assert repository._connection is None
        await _assert_closed(opened[0])

        thread = await repository.create()
        assert await repository.read(thread.UUID) == thread
    finally:
        await _close_all(repository, opened)


async def test_a_failed_schema_commit_caches_nothing_and_closes(monkeypatch):
    opened = _break_first_connection(
        monkeypatch, ("commit",), sqlite3.OperationalError("commit failed")
    )
    repository = ThreadRepository(db_path=":memory:")
    try:
        with pytest.raises(sqlite3.OperationalError, match="commit failed"):
            await repository.create()

        assert repository._connection is None
        await _assert_closed(opened[0])
    finally:
        await _close_all(repository, opened)


async def test_a_cancelled_schema_step_caches_nothing_and_closes(monkeypatch):
    opened = _break_first_connection(
        monkeypatch,
        ("execute", "executescript", "commit"),
        asyncio.CancelledError(),
    )
    repository = ThreadRepository(db_path=":memory:")
    try:
        with pytest.raises(asyncio.CancelledError):
            await repository.create()

        assert repository._connection is None
        await _assert_closed(opened[0])
    finally:
        await _close_all(repository, opened)
