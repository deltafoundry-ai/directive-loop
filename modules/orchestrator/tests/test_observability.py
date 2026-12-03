"""Tests for the observability event logger (M21)."""
import json
import logging
import re
from pathlib import Path

import pytest

import app.orchestrator as orchestrator
from app.orchestrator import observability
from app.orchestrator.observability import log_event

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")


def _read(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def test_flat_payload_schema(tmp_path):
    await log_event(
        tmp_path, "t1", "TEST_EVENT", {"milestone_index": 1, "custom_field": "val"}
    )
    (entry,) = _read(tmp_path / ".claude" / "t1.jsonl")
    assert {"timestamp", "thread_id", "event_type", "milestone_index", "custom_field"} <= set(entry)
    assert "payload" not in entry
    assert entry["thread_id"] == "t1"
    assert entry["event_type"] == "TEST_EVENT"
    assert entry["milestone_index"] == 1
    assert entry["custom_field"] == "val"
    assert TS_RE.match(entry["timestamp"])


async def test_nested_directory_created_on_demand(tmp_path):
    project_path = tmp_path / "a" / "b"
    assert not (tmp_path / "a").exists()
    await log_event(project_path, "thread-123", "TEST_EVENT", {})
    assert (tmp_path / "a" / "b" / ".claude" / "thread-123.jsonl").is_file()


async def test_str_project_path_accepted(tmp_path):
    await log_event(str(tmp_path), "t", "E", {"k": 1})
    assert _read(tmp_path / ".claude" / "t.jsonl")[0]["k"] == 1


async def test_append_mode_multiple_lines_in_order(tmp_path):
    for i in range(3):
        await log_event(tmp_path, "t1", "E", {"n": i})
    entries = _read(tmp_path / ".claude" / "t1.jsonl")
    assert [e["n"] for e in entries] == [0, 1, 2]


async def test_separate_threads_separate_files(tmp_path):
    await log_event(tmp_path, "a", "E", {})
    await log_event(tmp_path, "b", "E", {})
    assert (tmp_path / ".claude" / "a.jsonl").is_file()
    assert (tmp_path / ".claude" / "b.jsonl").is_file()


async def test_serialization_failure_raises_and_leaves_no_file(tmp_path):
    with pytest.raises(TypeError):
        await log_event(tmp_path, "t1", "E", {"path": Path("/non/serializable")})
    assert not (tmp_path / ".claude").exists()
    assert list(tmp_path.rglob("*.jsonl")) == []


async def test_serialization_failure_does_not_touch_existing_file(tmp_path):
    await log_event(tmp_path, "t1", "E", {"n": 1})
    with pytest.raises(TypeError):
        await log_event(tmp_path, "t1", "E", {"path": Path("/x")})
    assert len(_read(tmp_path / ".claude" / "t1.jsonl")) == 1


async def test_io_failure_suppressed_and_warned(tmp_path, caplog):
    (tmp_path / ".claude").write_text("i am a file, not a directory")
    with caplog.at_level(logging.WARNING, logger=observability.logger.name):
        result = await log_event(tmp_path, "t1", "TEST_EVENT", {"x": 1})
    assert result is None
    records = [r for r in caplog.records if r.name == observability.logger.name]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert record.msg == "observability: could not append %s to %s (%s) — event dropped"
    assert record.args[0] == "TEST_EVENT"
    assert record.args[1] == tmp_path / ".claude"
    assert isinstance(record.args[2], OSError)
    assert "TEST_EVENT" in record.getMessage()
    assert "event dropped" in record.getMessage()


def test_event_type_constants():
    assert observability.MILESTONE_START == "MILESTONE_START"
    assert observability.MILESTONE_END == "MILESTONE_END"


def test_facade_lazy_import_resolution():
    from app.orchestrator import MILESTONE_END, MILESTONE_START, log_event as facade_log_event

    assert facade_log_event is not None
    assert facade_log_event is observability.log_event
    assert MILESTONE_START == "MILESTONE_START"
    assert MILESTONE_END == "MILESTONE_END"


def test_facade_maps_new_exports_absolute():
    for name in ("log_event", "MILESTONE_START", "MILESTONE_END"):
        assert orchestrator._LAZY_IMPORTS[name] == "app.orchestrator.observability"


def test_prior_lazy_import_keys_preserved():
    prior = {
        "init_project": "app.orchestrator.bootstrap",
        "start_target_runtime": "app.orchestrator.bootstrap",
        "BlueprintValidationError": "app.orchestrator.bootstrap",
        "BootstrapError": "app.orchestrator.bootstrap",
    }
    for key, value in prior.items():
        assert orchestrator._LAZY_IMPORTS[key] == value
