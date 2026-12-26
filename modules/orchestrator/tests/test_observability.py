import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import pytest

import app.orchestrator as orchestrator
from app.orchestrator.observability import MILESTONE_END, MILESTONE_START, log_event

WARNING_FORMAT = "observability: could not append %s to %s (%s) — event dropped"

# Copied from the file as it stood at this milestone's start.
PRIOR_LAZY_IMPORTS = {
    "init_project": "app.orchestrator.bootstrap",
    "start_target_runtime": "app.orchestrator.bootstrap",
    "BlueprintValidationError": "app.orchestrator.bootstrap",
    "BootstrapError": "app.orchestrator.bootstrap",
}


def _read_lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def test_flat_payload_spread(tmp_path):
    await log_event(tmp_path, "t1", "SOME_EVENT", {"milestone_index": 1, "custom_field": "val"})
    (entry,) = _read_lines(tmp_path / ".claude" / "t1.jsonl")
    assert entry["milestone_index"] == 1
    assert entry["custom_field"] == "val"
    assert "payload" not in entry
    assert entry["thread_id"] == "t1"
    assert entry["event_type"] == "SOME_EVENT"
    assert entry["timestamp"].endswith("Z")
    parsed = datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00"))
    assert parsed.utcoffset() == timezone.utc.utcoffset(None)


async def test_payload_key_named_payload_is_kept_only_when_supplied(tmp_path):
    await log_event(tmp_path, "t1", "E", {"payload": "explicit"})
    (entry,) = _read_lines(tmp_path / ".claude" / "t1.jsonl")
    assert entry["payload"] == "explicit"


async def test_creates_missing_parent_directories(tmp_path):
    project_path = tmp_path / "a" / "b"
    assert not (tmp_path / "a").exists()
    await log_event(project_path, "thread-123", "E", {})
    log_file = tmp_path / "a" / "b" / ".claude" / "thread-123.jsonl"
    assert log_file.is_file()
    (entry,) = _read_lines(log_file)
    assert entry["event_type"] == "E"
    assert entry["thread_id"] == "thread-123"


async def test_accepts_str_project_path(tmp_path):
    await log_event(str(tmp_path), "t1", "E", {})
    assert (tmp_path / ".claude" / "t1.jsonl").is_file()


async def test_append_mode_accumulates_in_order(tmp_path):
    for i in range(3):
        await log_event(tmp_path, "t1", "E", {"milestone_index": i})
    entries = _read_lines(tmp_path / ".claude" / "t1.jsonl")
    assert [e["milestone_index"] for e in entries] == [0, 1, 2]


async def test_threads_are_isolated_in_separate_files(tmp_path):
    await log_event(tmp_path, "t1", "E", {})
    await log_event(tmp_path, "t2", "E", {})
    assert len(_read_lines(tmp_path / ".claude" / "t1.jsonl")) == 1
    assert len(_read_lines(tmp_path / ".claude" / "t2.jsonl")) == 1


async def test_non_serializable_payload_raises_and_writes_nothing(tmp_path):
    with pytest.raises(TypeError):
        await log_event(tmp_path, "t1", "E", {"bad": Path("/some/path")})
    assert not (tmp_path / ".claude" / "t1.jsonl").exists()
    assert not (tmp_path / ".claude").exists()


async def test_disk_error_is_suppressed_and_warned(tmp_path, caplog):
    (tmp_path / ".claude").write_text("not a directory")
    with caplog.at_level(logging.WARNING, logger="app.orchestrator.observability"):
        result = await log_event(tmp_path, "thread-err", "TEST_EVENT", {"key": "val"})
    assert result is None
    records = [r for r in caplog.records if r.name == "app.orchestrator.observability"]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert record.msg == WARNING_FORMAT
    event_type, log_dir, exc = record.args
    assert event_type == "TEST_EVENT"
    assert log_dir == tmp_path / ".claude"
    assert isinstance(exc, OSError)
    assert record.getMessage() == WARNING_FORMAT % (event_type, log_dir, exc)
    assert "thread-err.jsonl" not in record.getMessage()


def test_event_type_constants():
    assert MILESTONE_START == "MILESTONE_START"
    assert MILESTONE_END == "MILESTONE_END"


def test_facade_exports_resolve():
    from app.orchestrator import MILESTONE_END as end
    from app.orchestrator import MILESTONE_START as start
    from app.orchestrator import log_event as facade_log_event

    assert facade_log_event is log_event
    assert start == "MILESTONE_START"
    assert end == "MILESTONE_END"


def test_lazy_imports_keep_prior_keys_and_use_absolute_paths():
    lazy = orchestrator._LAZY_IMPORTS
    for key, module in PRIOR_LAZY_IMPORTS.items():
        assert lazy[key] == module
        assert getattr(orchestrator, key) is not None
    for key in ("log_event", "MILESTONE_START", "MILESTONE_END"):
        assert lazy[key] == "app.orchestrator.observability"
    assert all(not value.startswith(".") for value in lazy.values())
