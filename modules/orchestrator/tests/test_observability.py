"""Tests for app.orchestrator.observability (M21)."""

import json
import logging
import re
from pathlib import Path

import pytest

import app.orchestrator as orchestrator
import app.orchestrator.observability as observability
from app.orchestrator.observability import MILESTONE_END, MILESTONE_START, log_event

THREAD = "thread-abc"
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")

# Entries present in _LAZY_IMPORTS at the start of M21 (copied as literals).
PRIOR_LAZY_IMPORTS = {
    "init_project": "app.orchestrator.bootstrap",
    "start_target_runtime": "app.orchestrator.bootstrap",
    "BlueprintValidationError": "app.orchestrator.bootstrap",
    "BootstrapError": "app.orchestrator.bootstrap",
}


def _read_lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def test_flat_payload_spread(tmp_path):
    payload = {"milestone_index": 1, "custom_field": "val"}
    await log_event(tmp_path, THREAD, "SOMETHING", payload)

    lines = _read_lines(tmp_path / ".claude" / f"{THREAD}.jsonl")
    assert len(lines) == 1
    entry = lines[0]
    assert entry["milestone_index"] == 1
    assert entry["custom_field"] == "val"
    assert entry["thread_id"] == THREAD
    assert entry["event_type"] == "SOMETHING"
    assert "payload" not in entry


async def test_timestamp_format(tmp_path):
    await log_event(tmp_path, THREAD, "E", {})
    entry = _read_lines(tmp_path / ".claude" / f"{THREAD}.jsonl")[0]
    assert TS_RE.match(entry["timestamp"])
    assert "+00:00" not in entry["timestamp"]


async def test_creates_nested_parent_directories(tmp_path):
    project_path = tmp_path / "a" / "b"
    assert not (tmp_path / "a").exists()
    await log_event(project_path, THREAD, "E", {})
    assert (tmp_path / "a" / "b" / ".claude" / f"{THREAD}.jsonl").is_file()


async def test_accepts_str_project_path(tmp_path):
    await log_event(str(tmp_path), THREAD, "E", {"k": 1})
    assert (tmp_path / ".claude" / f"{THREAD}.jsonl").is_file()


async def test_failure_suppression_on_unwritable_partition(tmp_path, caplog):
    (tmp_path / ".claude").write_text("i am a file, not a directory")
    with caplog.at_level(logging.WARNING, logger=observability.logger.name):
        result = await log_event(tmp_path, THREAD, "E", {})
    assert result is None

    records = [r for r in caplog.records if r.name == observability.logger.name]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert record.msg == "observability: could not append %s to %s (%s) — event dropped"
    assert record.args[0] == "E"
    assert record.args[1] == tmp_path / ".claude"
    assert isinstance(record.args[2], OSError)
    # The pre-existing file is untouched.
    assert (tmp_path / ".claude").read_text() == "i am a file, not a directory"


async def test_type_error_propagates_and_leaves_no_file(tmp_path):
    with pytest.raises(TypeError):
        await log_event(tmp_path, THREAD, "E", {"bad": Path("/x")})
    assert not (tmp_path / ".claude" / f"{THREAD}.jsonl").exists()
    assert not (tmp_path / ".claude").exists()


async def test_multiple_appends_same_file(tmp_path):
    await log_event(tmp_path, THREAD, "A", {"n": 1})
    await log_event(tmp_path, THREAD, "B", {"n": 2})
    path = tmp_path / ".claude" / f"{THREAD}.jsonl"
    lines = _read_lines(path)
    assert [(e["event_type"], e["n"]) for e in lines] == [("A", 1), ("B", 2)]
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2


async def test_separate_threads_use_separate_files(tmp_path):
    await log_event(tmp_path, "t1", "E", {})
    await log_event(tmp_path, "t2", "E", {})
    assert (tmp_path / ".claude" / "t1.jsonl").is_file()
    assert (tmp_path / ".claude" / "t2.jsonl").is_file()


def test_constants_identity():
    assert MILESTONE_START == "MILESTONE_START"
    assert MILESTONE_END == "MILESTONE_END"


def test_lazy_exports_resolve_and_prior_entries_remain():
    assert orchestrator.log_event is log_event
    assert orchestrator.MILESTONE_START == "MILESTONE_START"
    assert orchestrator.MILESTONE_END == "MILESTONE_END"

    lazy = orchestrator._LAZY_IMPORTS
    assert lazy["log_event"] == "app.orchestrator.observability"
    assert lazy["MILESTONE_START"] == "app.orchestrator.observability"
    assert lazy["MILESTONE_END"] == "app.orchestrator.observability"
    for name, module in PRIOR_LAZY_IMPORTS.items():
        assert lazy[name] == module
    assert all(not module.startswith(".") for module in lazy.values())
