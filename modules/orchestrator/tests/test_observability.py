"""Tests for the Foreman event log and its lazy exports."""

import inspect
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import mock_open, patch

import pytest

import app.orchestrator as orchestrator
import app.orchestrator.observability as observability
from app.orchestrator.observability import log_event

LOGGER_NAME = "app.orchestrator.observability"
WARNING_FORMAT = (
    "observability: could not append %s to %s (%s) \N{EM DASH} event dropped"
)
TIMESTAMP_PATTERN = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z"
PRIOR_LAZY_IMPORT_KEYS = (
    "init_project",
    "start_target_runtime",
    "BlueprintValidationError",
    "BootstrapError",
)
NEW_EXPORTS = ("log_event", "MILESTONE_START", "MILESTONE_END")


def read_entries(path: Path) -> list[dict]:
    """Parse every line of a JSONL file that ends in a newline."""
    text = path.read_text(encoding="utf-8")
    assert text.endswith("\n")
    return [json.loads(line) for line in text.splitlines()]


def warnings_from(caplog) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == LOGGER_NAME and r.levelno == logging.WARNING
    ]


class TestContract:
    def test_event_type_constants(self):
        assert observability.MILESTONE_START == "MILESTONE_START"
        assert observability.MILESTONE_END == "MILESTONE_END"
        assert not hasattr(observability, "PHASE_START")
        assert not hasattr(observability, "PHASE_END")

    def test_signature_is_four_parameter_coroutine(self):
        assert list(inspect.signature(log_event).parameters) == [
            "project_path",
            "thread_id",
            "event_type",
            "payload",
        ]
        assert inspect.iscoroutinefunction(log_event)


class TestEntry:
    async def test_payload_is_spread_at_the_top_level(self, tmp_path):
        payload = {
            "milestone_index": 3,
            "milestone_name": "Events",
            "unlisted_key": [1, {"a": None}],
        }

        assert await log_event(tmp_path, "t-1", "MILESTONE_START", payload) is None

        [entry] = read_entries(tmp_path / ".claude" / "t-1.jsonl")
        assert "payload" not in entry
        timestamp = entry.pop("timestamp")
        assert isinstance(timestamp, str)
        assert entry == {
            "thread_id": "t-1",
            "event_type": "MILESTONE_START",
            **payload,
        }

    async def test_timestamp_is_utc_with_t_and_z(self, tmp_path):
        before = datetime.now(timezone.utc)
        await log_event(tmp_path, "t-1", "E", {})
        after = datetime.now(timezone.utc)

        [entry] = read_entries(tmp_path / ".claude" / "t-1.jsonl")
        assert re.fullmatch(TIMESTAMP_PATTERN, entry["timestamp"])
        assert before <= datetime.fromisoformat(entry["timestamp"]) <= after


class TestPartition:
    @pytest.mark.parametrize("convert", [str, Path])
    async def test_writes_under_dot_claude_only(self, tmp_path, convert):
        await log_event(convert(tmp_path), "t-1", "E", {})

        assert sorted(
            p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")
        ) == [".claude", ".claude/t-1.jsonl"]

    async def test_missing_parent_directories_are_created(self, tmp_path):
        project_path = tmp_path / "a" / "b"

        await log_event(project_path, "t-1", "E", {})

        assert (project_path / ".claude" / "t-1.jsonl").is_file()

    async def test_appends_per_thread(self, tmp_path):
        await log_event(tmp_path, "t-1", "first", {})
        await log_event(tmp_path, "t-1", "second", {})
        await log_event(tmp_path, "t-2", "other", {})

        first = read_entries(tmp_path / ".claude" / "t-1.jsonl")
        other = read_entries(tmp_path / ".claude" / "t-2.jsonl")
        assert [e["event_type"] for e in first] == ["first", "second"]
        assert [e["event_type"] for e in other] == ["other"]

    async def test_one_write_call_per_event(self, tmp_path):
        opener = mock_open()
        with patch("builtins.open", opener):
            await log_event(tmp_path, "t-1", "E", {"k": 1})

        opener.return_value.write.assert_called_once()
        [line] = opener.return_value.write.call_args.args
        assert line.endswith("\n")
        assert json.loads(line)["k"] == 1


class TestFailures:
    @staticmethod
    def assert_dropped_warning(caplog, event_type: str, log_dir: Path):
        [record] = warnings_from(caplog)
        assert record.msg == WARNING_FORMAT
        logged_type, logged_dir, exc = record.args
        assert logged_type == event_type
        assert logged_dir == log_dir
        assert isinstance(exc, OSError)
        assert record.getMessage() == WARNING_FORMAT % (event_type, log_dir, exc)

    @pytest.mark.parametrize("convert", [str, Path])
    async def test_mkdir_failure_is_suppressed(self, tmp_path, caplog, convert):
        (tmp_path / ".claude").write_text("not a directory", encoding="utf-8")

        assert await log_event(convert(tmp_path), "t-1", "E", {}) is None

        self.assert_dropped_warning(caplog, "E", tmp_path / ".claude")

    async def test_open_failure_is_suppressed(self, tmp_path, caplog):
        (tmp_path / ".claude" / "t-1.jsonl").mkdir(parents=True)

        assert await log_event(tmp_path, "t-1", "E", {}) is None

        self.assert_dropped_warning(caplog, "E", tmp_path / ".claude")

    async def test_other_errors_are_not_suppressed(self, tmp_path, caplog):
        with patch("builtins.open", side_effect=RuntimeError("boom")):
            with pytest.raises(RuntimeError, match="boom"):
                await log_event(tmp_path, "t-1", "E", {})

        assert warnings_from(caplog) == []

    async def test_unserializable_payload_touches_nothing(self, tmp_path):
        with pytest.raises(TypeError):
            await log_event(tmp_path, "t-1", "E", {"bad": Path("/x")})

        assert list(tmp_path.iterdir()) == []

    async def test_unserializable_payload_appends_no_partial_line(self, tmp_path):
        await log_event(tmp_path, "t-1", "E", {})
        log_file = tmp_path / ".claude" / "t-1.jsonl"
        before = log_file.read_bytes()

        with pytest.raises(TypeError):
            await log_event(tmp_path, "t-1", "E", {"ok": 1, "bad": Path("/x")})

        assert log_file.read_bytes() == before


class TestLazyExports:
    def test_exports_resolve_to_the_module_objects(self):
        from app.orchestrator import MILESTONE_END, MILESTONE_START
        from app.orchestrator import log_event as exported_log_event

        assert exported_log_event is observability.log_event
        assert MILESTONE_START is observability.MILESTONE_START
        assert MILESTONE_END is observability.MILESTONE_END

    def test_exports_use_absolute_paths(self):
        for name in NEW_EXPORTS:
            assert orchestrator._LAZY_IMPORTS[name] == LOGGER_NAME

    def test_no_prior_key_removed(self):
        assert set(PRIOR_LAZY_IMPORT_KEYS) <= set(orchestrator._LAZY_IMPORTS)
