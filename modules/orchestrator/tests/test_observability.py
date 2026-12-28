"""Observability event logger and its package exports."""

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

import app.orchestrator
import app.orchestrator.observability as observability

THREAD_ID = "thread-1"
WARNING = "observability: could not append %s to %s (%s) — event dropped"

# The registry's keys as they stood before the observability exports.
PRIOR_LAZY_IMPORT_KEYS = frozenset(
    {
        "init_project",
        "start_target_runtime",
        "BlueprintValidationError",
        "BootstrapError",
    }
)
EXPORTS = ("log_event", "MILESTONE_START", "MILESTONE_END")


def _log_file(project_path: Path) -> Path:
    return project_path / ".claude" / f"{THREAD_ID}.jsonl"


def _entries(project_path: Path) -> list[dict]:
    text = _log_file(project_path).read_text(encoding="utf-8")
    assert text.endswith("\n")
    return [json.loads(line) for line in text.splitlines()]


class TestEntrySchema:
    async def test_payload_is_spread_to_top_level(self, tmp_path):
        await observability.log_event(
            tmp_path, THREAD_ID, "TEST_EVENT", {"k1": "v1", "count": 42}
        )

        [entry] = _entries(tmp_path)
        assert entry["k1"] == "v1"
        assert entry["count"] == 42
        assert "payload" not in entry

    async def test_timestamp_thread_and_event_type(self, tmp_path):
        before = datetime.now(timezone.utc)
        await observability.log_event(tmp_path, THREAD_ID, "TEST_EVENT", {})
        after = datetime.now(timezone.utc)

        [entry] = _entries(tmp_path)
        assert entry["timestamp"].endswith("Z")
        assert "+00:00" not in entry["timestamp"]
        stamp = datetime.fromisoformat(entry["timestamp"])
        assert stamp.utcoffset() == timedelta(0)
        assert before <= stamp <= after
        assert entry["thread_id"] == THREAD_ID
        assert entry["event_type"] == "TEST_EVENT"


class TestLogFile:
    async def test_missing_parents_are_created(self, tmp_path):
        project_path = tmp_path / "a" / "b"
        assert not (tmp_path / "a").exists()

        await observability.log_event(project_path, THREAD_ID, "E", {})

        [entry] = _entries(project_path)
        assert entry["event_type"] == "E"

    async def test_string_project_path(self, tmp_path):
        await observability.log_event(str(tmp_path), THREAD_ID, "E", {})

        assert len(_entries(tmp_path)) == 1

    async def test_events_append_in_order(self, tmp_path):
        for index in range(3):
            await observability.log_event(
                tmp_path, THREAD_ID, "E", {"milestone_index": index}
            )
            assert len(_entries(tmp_path)) == index + 1

        assert [e["milestone_index"] for e in _entries(tmp_path)] == [0, 1, 2]


class TestFailures:
    async def test_unwritable_partition_directory_is_suppressed(self, tmp_path):
        (tmp_path / ".claude").write_text("not a directory", encoding="utf-8")

        with patch.object(observability.logger, "warning") as warning:
            await observability.log_event(
                str(tmp_path), THREAD_ID, "TEST_EVENT", {"foo": "bar"}
            )

        warning.assert_called_once()
        message, event_type, log_dir, exc = warning.call_args.args
        assert message == WARNING
        assert event_type == "TEST_EVENT"
        assert log_dir == tmp_path / ".claude"
        assert isinstance(exc, OSError)

    async def test_unopenable_log_file_is_suppressed(self, tmp_path, caplog):
        _log_file(tmp_path).mkdir(parents=True)

        with caplog.at_level(logging.WARNING):
            await observability.log_event(tmp_path, THREAD_ID, "TEST_EVENT", {})

        [record] = caplog.records
        assert record.name == "app.orchestrator.observability"
        assert record.levelno == logging.WARNING
        assert record.msg == WARNING
        assert record.args[:2] == ("TEST_EVENT", tmp_path / ".claude")
        assert isinstance(record.args[2], IsADirectoryError)

    async def test_unserializable_payload_raises_before_any_write(self, tmp_path):
        with pytest.raises(TypeError):
            await observability.log_event(
                tmp_path, THREAD_ID, "TEST_EVENT", {"unserializable": Path("/tmp")}
            )

        assert not _log_file(tmp_path).exists()
        assert not (tmp_path / ".claude").exists()

    async def test_unserializable_payload_keeps_earlier_lines(self, tmp_path):
        await observability.log_event(tmp_path, THREAD_ID, "E", {})
        written = _log_file(tmp_path).read_bytes()

        with pytest.raises(TypeError):
            await observability.log_event(
                tmp_path, THREAD_ID, "E", {"ok": 1, "unserializable": object()}
            )

        assert _log_file(tmp_path).read_bytes() == written


class TestExports:
    def test_facade_resolves_to_the_module_symbols(self):
        from app.orchestrator import MILESTONE_END, MILESTONE_START, log_event

        assert log_event is observability.log_event
        assert MILESTONE_START == "MILESTONE_START"
        assert MILESTONE_END == "MILESTONE_END"

    def test_exports_map_to_absolute_path(self):
        for name in EXPORTS:
            assert app.orchestrator._LAZY_IMPORTS[name] == (
                "app.orchestrator.observability"
            )

    def test_no_prior_key_removed(self):
        assert PRIOR_LAZY_IMPORT_KEYS <= set(app.orchestrator._LAZY_IMPORTS)
