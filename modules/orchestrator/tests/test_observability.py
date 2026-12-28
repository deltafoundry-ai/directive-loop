"""Unit tests for the observability event logger (M21)."""
import asyncio
import json
import logging
import re
from pathlib import Path

import pytest

import app.orchestrator as orchestrator
import app.orchestrator.observability as observability
from app.orchestrator.observability import MILESTONE_END, MILESTONE_START, log_event

WARNING_FMT = "observability: could not append %s to %s (%s) — event dropped"

# Prior export entries, copied from __init__.py as it stood at M21 start.
PRIOR_LAZY_IMPORTS = {
    "init_project": "app.orchestrator.bootstrap",
    "start_target_runtime": "app.orchestrator.bootstrap",
    "BlueprintValidationError": "app.orchestrator.bootstrap",
    "BootstrapError": "app.orchestrator.bootstrap",
}


def _run(coro):
    return asyncio.run(coro)


def _read_lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_flat_spread_payload_schema(tmp_path):
    payload = {"milestone_index": 7, "milestone_name": "MILESTONE_7", "container": "box-delta-1"}
    _run(log_event(tmp_path, "t1", MILESTONE_START, payload))
    (entry,) = _read_lines(tmp_path / ".claude" / "t1.jsonl")
    assert entry["milestone_index"] == 7
    assert entry["milestone_name"] == "MILESTONE_7"
    assert entry["container"] == "box-delta-1"
    assert entry["thread_id"] == "t1"
    assert entry["event_type"] == "MILESTONE_START"
    assert "payload" not in entry


def test_timestamp_format(tmp_path):
    _run(log_event(tmp_path, "t1", MILESTONE_START, {}))
    (entry,) = _read_lines(tmp_path / ".claude" / "t1.jsonl")
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$", entry["timestamp"])
    assert "+00:00" not in entry["timestamp"]


def test_event_type_constants():
    assert MILESTONE_START == "MILESTONE_START"
    assert MILESTONE_END == "MILESTONE_END"


def test_nested_directory_creation(tmp_path):
    project_path = tmp_path / "a" / "b"
    assert not (tmp_path / "a").exists()
    _run(log_event(project_path, "thread-123", MILESTONE_START, {}))
    assert (tmp_path / "a" / "b" / ".claude" / "thread-123.jsonl").is_file()


def test_accepts_str_project_path(tmp_path):
    _run(log_event(str(tmp_path), "t1", MILESTONE_END, {"k": 1}))
    assert (tmp_path / ".claude" / "t1.jsonl").is_file()


def test_append_mode_multiple_events(tmp_path):
    _run(log_event(tmp_path, "t1", MILESTONE_START, {"n": 1}))
    _run(log_event(tmp_path, "t1", MILESTONE_END, {"n": 2}))
    lines = (tmp_path / ".claude" / "t1.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    parsed = [json.loads(line) for line in lines]
    assert all(isinstance(p, dict) for p in parsed)
    assert [p["n"] for p in parsed] == [1, 2]


def test_serialization_failure_propagates_and_leaves_nothing(tmp_path):
    with pytest.raises(TypeError):
        _run(log_event(tmp_path, "t1", "E", {"bad": Path("/some/path")}))
    assert not list(tmp_path.rglob("*.jsonl"))


def test_serialization_failure_does_not_touch_existing_file(tmp_path):
    _run(log_event(tmp_path, "t1", "E", {"ok": 1}))
    path = tmp_path / ".claude" / "t1.jsonl"
    before = path.read_text(encoding="utf-8")
    with pytest.raises(TypeError):
        _run(log_event(tmp_path, "t1", "E", {"bad": Path("/x")}))
    assert path.read_text(encoding="utf-8") == before


def test_failure_suppression_on_unwritable_directory(tmp_path, caplog):
    (tmp_path / ".claude").write_text("i am a file", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=observability.__name__):
        result = _run(log_event(tmp_path, "thread-abc", "TEST_EVENT", {"key": "val"}))
    assert result is None
    records = [r for r in caplog.records if r.name == observability.__name__]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert record.msg == WARNING_FMT
    event_type, log_dir, exc = record.args
    assert event_type == "TEST_EVENT"
    assert log_dir == tmp_path / ".claude"
    assert isinstance(exc, OSError)


def test_lazy_exports_resolve():
    from app.orchestrator import MILESTONE_END as me
    from app.orchestrator import MILESTONE_START as ms
    from app.orchestrator import log_event as le

    assert le is observability.log_event
    assert ms == observability.MILESTONE_START
    assert me == observability.MILESTONE_END


def test_new_lazy_entries_are_absolute():
    for name in ("log_event", "MILESTONE_START", "MILESTONE_END"):
        assert orchestrator._LAZY_IMPORTS[name] == "app.orchestrator.observability"


def test_no_prior_export_removed():
    for key, value in PRIOR_LAZY_IMPORTS.items():
        assert orchestrator._LAZY_IMPORTS.get(key) == value
