"""Tests for the observability event logger and its lazy facade exports."""

import asyncio
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import app.orchestrator as orchestrator
from app.orchestrator import observability
from app.orchestrator.observability import MILESTONE_END, MILESTONE_START, log_event

THREAD = "11111111-2222-3333-4444-555555555555"

PRIOR_EXPORTS = {
    "init_project": "app.orchestrator.bootstrap",
    "start_target_runtime": "app.orchestrator.bootstrap",
    "BlueprintValidationError": "app.orchestrator.bootstrap",
    "BootstrapError": "app.orchestrator.bootstrap",
}


def _read_lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_flat_spread_payload(tmp_path):
    asyncio.run(
        log_event(
            tmp_path,
            THREAD,
            "TEST_EVENT",
            {"milestone_index": 1, "custom_field": "val"},
        )
    )
    (entry,) = _read_lines(tmp_path / ".claude" / f"{THREAD}.jsonl")
    for key in ("milestone_index", "custom_field", "timestamp", "thread_id", "event_type"):
        assert key in entry
    assert entry["milestone_index"] == 1
    assert entry["custom_field"] == "val"
    assert entry["thread_id"] == THREAD
    assert entry["event_type"] == "TEST_EVENT"
    assert "payload" not in entry


def test_timestamp_is_utc_z_suffixed(tmp_path):
    asyncio.run(log_event(tmp_path, THREAD, "E", {}))
    (entry,) = _read_lines(tmp_path / ".claude" / f"{THREAD}.jsonl")
    stamp = entry["timestamp"]
    assert stamp.endswith("Z")
    assert "+00:00" not in stamp
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    assert parsed.utcoffset() == timedelta(0)


def test_partition_path_and_directory_creation(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    assert not (project / ".claude").exists()
    asyncio.run(log_event(str(project), THREAD, "E", {"a": 1}))
    expected = project / ".claude" / f"{THREAD}.jsonl"
    assert expected.is_file()
    assert [p.name for p in (project / ".claude").iterdir()] == [f"{THREAD}.jsonl"]


def test_nested_missing_project_path_is_created(tmp_path):
    project = tmp_path / "a" / "b"
    asyncio.run(log_event(project, THREAD, "E", {}))
    assert (project / ".claude" / f"{THREAD}.jsonl").is_file()


def test_append_mode_keeps_earlier_lines(tmp_path):
    async def go():
        await log_event(tmp_path, THREAD, MILESTONE_START, {"milestone_index": 1})
        await log_event(tmp_path, THREAD, MILESTONE_END, {"milestone_index": 1})
        await log_event(tmp_path, THREAD, MILESTONE_START, {"milestone_index": 2})

    asyncio.run(go())
    entries = _read_lines(tmp_path / ".claude" / f"{THREAD}.jsonl")
    assert [e["event_type"] for e in entries] == [
        "MILESTONE_START",
        "MILESTONE_END",
        "MILESTONE_START",
    ]
    assert [e["milestone_index"] for e in entries] == [1, 1, 2]


def test_separate_threads_use_separate_files(tmp_path):
    async def go():
        await log_event(tmp_path, "t-a", "E", {})
        await log_event(tmp_path, "t-b", "E", {})

    asyncio.run(go())
    assert (tmp_path / ".claude" / "t-a.jsonl").is_file()
    assert (tmp_path / ".claude" / "t-b.jsonl").is_file()


def test_disk_fault_is_suppressed_and_warned(tmp_path, caplog):
    # A regular file where the partition directory should be: mkdir fails.
    (tmp_path / ".claude").write_text("not a directory", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="app.orchestrator.observability"):
        asyncio.run(log_event(tmp_path, THREAD, "TEST_EVENT", {"x": 1}))
    records = [r for r in caplog.records if r.name == "app.orchestrator.observability"]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert record.msg == "observability: could not append %s to %s (%s) — event dropped"
    assert record.args[0] == "TEST_EVENT"
    assert record.args[1] == tmp_path / ".claude"
    assert isinstance(record.args[2], OSError)
    assert (tmp_path / ".claude").read_text(encoding="utf-8") == "not a directory"


def test_serialization_failure_propagates_and_writes_nothing(tmp_path):
    with pytest.raises(TypeError):
        asyncio.run(log_event(tmp_path, THREAD, "E", {"bad": Path("/some/path")}))
    assert not (tmp_path / ".claude" / f"{THREAD}.jsonl").exists()
    assert not (tmp_path / ".claude").exists()
    assert list(tmp_path.rglob("*.jsonl")) == []


def test_serialization_failure_not_suppressed_even_when_disk_faulty(tmp_path, caplog):
    (tmp_path / ".claude").write_text("x", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="app.orchestrator.observability"):
        with pytest.raises(TypeError):
            asyncio.run(log_event(tmp_path, THREAD, "E", {"bad": object()}))
    assert caplog.records == []


def test_constants_value_and_type():
    assert MILESTONE_START == "MILESTONE_START"
    assert isinstance(MILESTONE_START, str)
    assert MILESTONE_END == "MILESTONE_END"
    assert isinstance(MILESTONE_END, str)


def test_module_logger_bound():
    assert observability.logger.name == "app.orchestrator.observability"


def test_facade_lazy_exports_resolve():
    from app.orchestrator import MILESTONE_END as end
    from app.orchestrator import MILESTONE_START as start
    from app.orchestrator import log_event as facade_log_event

    assert facade_log_event is log_event
    assert start == "MILESTONE_START"
    assert end == "MILESTONE_END"


def test_facade_registers_absolute_paths_and_keeps_prior_entries():
    lazy = orchestrator._LAZY_IMPORTS
    for name in ("log_event", "MILESTONE_START", "MILESTONE_END"):
        assert lazy[name] == "app.orchestrator.observability"
    for name, module in PRIOR_EXPORTS.items():
        assert lazy[name] == module
    assert all(not module.startswith(".") for module in lazy.values())
