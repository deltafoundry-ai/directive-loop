"""Tests for the JSONL observability event logger."""
import inspect
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import app.orchestrator
import app.orchestrator.observability as observability
from app.orchestrator.observability import log_event

LOGGER_NAME = "app.orchestrator.observability"
THREAD_ID = "3f2b8c1e-9d4a-4f6b-8a27-5c0e1d9b7a42"
PRIOR_LAZY_IMPORTS = {
    "init_project": "app.orchestrator.bootstrap",
    "start_target_runtime": "app.orchestrator.bootstrap",
    "BlueprintValidationError": "app.orchestrator.bootstrap",
    "BootstrapError": "app.orchestrator.bootstrap",
}


def _log_file(project_path, thread_id=THREAD_ID):
    return Path(project_path) / ".claude" / f"{thread_id}.jsonl"


def _entries(path):
    text = path.read_text(encoding="utf-8")
    assert text.endswith("\n")
    return [json.loads(line) for line in text.splitlines()]


def _warnings(caplog):
    return [r for r in caplog.records if r.levelno == logging.WARNING]


def test_signature_is_the_four_parameters():
    assert inspect.iscoroutinefunction(log_event)
    assert list(inspect.signature(log_event).parameters) == [
        "project_path",
        "thread_id",
        "event_type",
        "payload",
    ]


@pytest.mark.parametrize("as_type", [str, Path])
async def test_payload_is_spread_into_the_top_level(tmp_path, as_type):
    payload = {"milestone_index": 1, "custom_field": "val"}

    result = await log_event(as_type(tmp_path), THREAD_ID, "TEST_EVENT", payload)

    assert result is None
    [entry] = _entries(_log_file(tmp_path))
    assert "payload" not in entry
    assert entry["milestone_index"] == 1
    assert entry["custom_field"] == "val"
    assert entry["thread_id"] == THREAD_ID
    assert entry["event_type"] == "TEST_EVENT"
    assert payload == {"milestone_index": 1, "custom_field": "val"}


async def test_timestamp_is_utc_iso_8601_with_z_suffix(tmp_path):
    await log_event(tmp_path, THREAD_ID, "TEST_EVENT", {})

    [entry] = _entries(_log_file(tmp_path))
    assert entry["timestamp"].endswith("Z")
    assert "+00:00" not in entry["timestamp"]
    parsed = datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00"))
    assert parsed.utcoffset() == timedelta(0)


async def test_missing_partition_directories_are_created(tmp_path):
    project_path = tmp_path / "a" / "b"
    assert not (tmp_path / "a").exists()

    await log_event(project_path, THREAD_ID, "TEST_EVENT", {})

    [entry] = _entries(tmp_path / "a" / "b" / ".claude" / f"{THREAD_ID}.jsonl")
    assert entry["event_type"] == "TEST_EVENT"
    assert entry["thread_id"] == THREAD_ID


async def test_events_append_in_call_order(tmp_path):
    for index in range(3):
        await log_event(tmp_path, THREAD_ID, f"EVENT_{index}", {"milestone_index": index})

    entries = _entries(_log_file(tmp_path))
    assert [e["event_type"] for e in entries] == ["EVENT_0", "EVENT_1", "EVENT_2"]
    assert [e["milestone_index"] for e in entries] == [0, 1, 2]


async def test_each_thread_has_its_own_file(tmp_path):
    await log_event(tmp_path, "thread-a", "A", {})
    await log_event(tmp_path, "thread-b", "B", {})

    [first] = _entries(_log_file(tmp_path, "thread-a"))
    [second] = _entries(_log_file(tmp_path, "thread-b"))
    assert (first["event_type"], second["event_type"]) == ("A", "B")


def _block_mkdir(project_path):
    """Put a regular file where the partition directory belongs."""
    (project_path / ".claude").write_text("not a directory", encoding="utf-8")


def _block_append(project_path):
    """Put a directory where the log file belongs, so only the open fails."""
    _log_file(project_path).mkdir(parents=True)


@pytest.mark.parametrize("block", [_block_mkdir, _block_append])
async def test_disk_fault_warns_and_drops_the_event(tmp_path, caplog, block):
    block(tmp_path)

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        await log_event(tmp_path, THREAD_ID, "TEST_EVENT", {"k": "v"})

    [record] = _warnings(caplog)
    assert record.name == LOGGER_NAME
    message = record.getMessage()
    assert message.startswith(
        "observability: could not append TEST_EVENT to "
        + str(Path(tmp_path) / ".claude")
        + " ("
    )
    assert message.endswith(") \N{EM DASH} event dropped")
    assert isinstance(record.args[2], OSError)


async def test_unserializable_payload_raises_and_creates_nothing(tmp_path):
    with pytest.raises(TypeError):
        await log_event(
            tmp_path, THREAD_ID, "TEST_EVENT", {"path": Path("/non/serializable")}
        )

    assert list(tmp_path.rglob("*.jsonl")) == []
    assert not (tmp_path / ".claude").exists()


async def test_unserializable_payload_leaves_the_log_untouched(tmp_path):
    await log_event(tmp_path, THREAD_ID, "FIRST", {})
    before = _log_file(tmp_path).read_bytes()

    with pytest.raises(TypeError):
        await log_event(
            tmp_path, THREAD_ID, "SECOND", {"ok": 1, "path": Path("/non/serializable")}
        )

    assert _log_file(tmp_path).read_bytes() == before


def test_facade_resolves_the_observability_exports():
    from app.orchestrator import MILESTONE_END, MILESTONE_START
    from app.orchestrator import log_event as exported_log_event

    assert exported_log_event is observability.log_event
    assert MILESTONE_START == "MILESTONE_START"
    assert MILESTONE_END == "MILESTONE_END"
    for name in ("log_event", "MILESTONE_START", "MILESTONE_END"):
        assert app.orchestrator._LAZY_IMPORTS[name] == LOGGER_NAME


def test_no_prior_export_was_removed():
    assert PRIOR_LAZY_IMPORTS.items() <= app.orchestrator._LAZY_IMPORTS.items()
    for name in PRIOR_LAZY_IMPORTS:
        assert getattr(app.orchestrator, name) is not None
