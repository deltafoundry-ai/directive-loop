"""Tests for ``app.orchestrator.observability`` and its lazy facade exports (§4.7, §4.10)."""

import asyncio
import inspect
import json
import logging
import re
from pathlib import Path

import pytest

import app.orchestrator as orchestrator
from app.orchestrator import observability
from app.orchestrator.observability import MILESTONE_END, MILESTONE_START, log_event

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")
PAYLOAD = {"milestone_index": 7, "milestone_name": "MILESTONE_7", "container": "box"}


def _read_lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def test_signature_has_exactly_four_parameters():
    params = list(inspect.signature(log_event).parameters)
    assert params == ["project_path", "thread_id", "event_type", "payload"]
    assert inspect.iscoroutinefunction(log_event)


def test_flat_payload_spread(tmp_path):
    asyncio.run(log_event(tmp_path, "t1", MILESTONE_START, PAYLOAD))
    (line,) = _read_lines(tmp_path / ".claude" / "t1.jsonl")
    entry = json.loads(line)
    assert entry["milestone_index"] == 7
    assert entry["milestone_name"] == "MILESTONE_7"
    assert entry["container"] == "box"
    assert entry["thread_id"] == "t1"
    assert entry["event_type"] == "MILESTONE_START"
    assert "payload" not in entry


def test_timestamp_is_utc_z_suffixed(tmp_path):
    asyncio.run(log_event(tmp_path, "t1", MILESTONE_END, {}))
    entry = json.loads(_read_lines(tmp_path / ".claude" / "t1.jsonl")[0])
    assert TS_RE.match(entry["timestamp"])
    assert "+00:00" not in entry["timestamp"]
    # A non-Z timestamp must not satisfy the regex (the check can fail).
    assert not TS_RE.match("2026-01-01T00:00:00+00:00")


def test_partition_path_and_directory_creation(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    assert not (project / ".claude").exists()
    asyncio.run(log_event(str(project), "thread-abc", MILESTONE_START, {"a": 1}))
    assert (project / ".claude").is_dir()
    assert (project / ".claude" / "thread-abc.jsonl").is_file()
    assert not (project / ".ai").exists()
    assert not (project / "thread-abc.jsonl").exists()


def test_append_mode_preserves_first_line(tmp_path):
    asyncio.run(log_event(tmp_path, "t1", MILESTONE_START, {"n": 1}))
    asyncio.run(log_event(tmp_path, "t1", MILESTONE_END, {"n": 2}))
    lines = _read_lines(tmp_path / ".claude" / "t1.jsonl")
    assert len(lines) == 2
    first, second = (json.loads(x) for x in lines)
    assert first["n"] == 1 and first["event_type"] == "MILESTONE_START"
    assert second["n"] == 2 and second["event_type"] == "MILESTONE_END"


def test_per_thread_isolation(tmp_path):
    asyncio.run(log_event(tmp_path, "a", MILESTONE_START, {}))
    asyncio.run(log_event(tmp_path, "b", MILESTONE_START, {}))
    assert len(_read_lines(tmp_path / ".claude" / "a.jsonl")) == 1
    assert len(_read_lines(tmp_path / ".claude" / "b.jsonl")) == 1


def test_io_failure_is_suppressed_with_warning(tmp_path, caplog):
    (tmp_path / ".claude").write_text("i am a file, not a directory")
    with caplog.at_level(logging.WARNING, logger="app.orchestrator.observability"):
        result = asyncio.run(log_event(tmp_path, "t1", MILESTONE_START, {"x": 1}))
    assert result is None
    records = [r for r in caplog.records if r.name == "app.orchestrator.observability"]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert record.msg == "observability: could not append %s to %s (%s) — event dropped"
    assert record.args[0] == "MILESTONE_START"
    assert record.args[1] == tmp_path / ".claude"
    message = record.getMessage()
    assert message.startswith(f"observability: could not append MILESTONE_START to {tmp_path / '.claude'} (")
    assert message.endswith(") — event dropped")
    # The partition directory, not the file path, is reported.
    assert "t1.jsonl" not in message
    # The pre-existing file is untouched.
    assert (tmp_path / ".claude").read_text() == "i am a file, not a directory"


def test_non_serializable_payload_raises_and_creates_nothing(tmp_path):
    with pytest.raises(TypeError):
        asyncio.run(log_event(tmp_path, "t1", MILESTONE_START, {"p": Path("/tmp/foo")}))
    assert not (tmp_path / ".claude" / "t1.jsonl").exists()
    assert not (tmp_path / ".claude").exists()


def test_serialization_failure_does_not_touch_existing_file(tmp_path):
    asyncio.run(log_event(tmp_path, "t1", MILESTONE_START, {"n": 1}))
    before = (tmp_path / ".claude" / "t1.jsonl").read_text()
    with pytest.raises(TypeError):
        asyncio.run(log_event(tmp_path, "t1", MILESTONE_END, {"p": Path("/tmp/foo")}))
    assert (tmp_path / ".claude" / "t1.jsonl").read_text() == before


def test_constants_are_name_equals_value():
    assert MILESTONE_START == "MILESTONE_START"
    assert MILESTONE_END == "MILESTONE_END"


def test_module_logger_is_bound_to_module_name():
    assert observability.logger.name == "app.orchestrator.observability"


class TestLazyFacade:
    def test_lazy_exports_resolve_to_observability_objects(self):
        assert orchestrator.log_event is observability.log_event
        assert orchestrator.MILESTONE_START == observability.MILESTONE_START
        assert orchestrator.MILESTONE_END == observability.MILESTONE_END

    def test_lazy_paths_are_absolute(self):
        for name in ("log_event", "MILESTONE_START", "MILESTONE_END"):
            assert orchestrator._LAZY_IMPORTS[name] == "app.orchestrator.observability"

    def test_prior_keys_remain(self):
        prior = {"init_project", "start_target_runtime", "BlueprintValidationError", "BootstrapError"}
        assert prior <= set(orchestrator._LAZY_IMPORTS)
        for name in prior:
            assert orchestrator._LAZY_IMPORTS[name] == "app.orchestrator.bootstrap"
