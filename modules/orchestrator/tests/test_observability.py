"""Tests for the observability event logger (``app.orchestrator.observability``) and its lazy
exports through the ``app.orchestrator`` package facade."""
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import app.orchestrator
import app.orchestrator.observability as observability
from app.orchestrator.observability import MILESTONE_END, MILESTONE_START, log_event

LOGGER_NAME = "app.orchestrator.observability"
DROPPED_MSG = "observability: could not append %s to %s (%s) — event dropped"

# ``_LAZY_IMPORTS`` keys as they stood before this milestone; none of these may be removed.
PRE_M21_LAZY_IMPORT_KEYS = frozenset(
    {"init_project", "start_target_runtime", "BlueprintValidationError", "BootstrapError"}
)
M21_LAZY_IMPORTS = {
    "log_event": "app.orchestrator.observability",
    "MILESTONE_START": "app.orchestrator.observability",
    "MILESTONE_END": "app.orchestrator.observability",
}


def _read_entries(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _dropped_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r for r in caplog.records
        if r.name == LOGGER_NAME and r.levelno == logging.WARNING and r.msg == DROPPED_MSG
    ]


class TestConstants:
    def test_constants_are_name_equals_value(self) -> None:
        assert MILESTONE_START == "MILESTONE_START"
        assert MILESTONE_END == "MILESTONE_END"

    def test_module_logger_bound_by_module_name(self) -> None:
        assert isinstance(observability.logger, logging.Logger)
        assert observability.logger.name == LOGGER_NAME


class TestSchema:
    async def test_payload_spread_flat_at_top_level(self, tmp_path: Path) -> None:
        payload = {"milestone_index": 3, "status": "ok", "unknown_extra": {"nested": [1, 2]}}
        await log_event(tmp_path, "thread-1", MILESTONE_START, payload)

        [entry] = _read_entries(tmp_path / ".claude" / "thread-1.jsonl")
        assert "payload" not in entry
        assert entry["thread_id"] == "thread-1"
        assert entry["event_type"] == "MILESTONE_START"
        assert entry["milestone_index"] == 3
        assert entry["status"] == "ok"
        assert entry["unknown_extra"] == {"nested": [1, 2]}
        assert set(entry) == {"timestamp", "thread_id", "event_type", "milestone_index", "status", "unknown_extra"}

    async def test_payload_key_named_payload_is_spread_not_nested(self, tmp_path: Path) -> None:
        # A payload that itself carries a "payload" key keeps it as a plain top-level key.
        await log_event(tmp_path, "t", "E", {"payload": "inner"})
        [entry] = _read_entries(tmp_path / ".claude" / "t.jsonl")
        assert entry["payload"] == "inner"
        assert entry["event_type"] == "E"

    async def test_empty_payload_writes_only_core_keys(self, tmp_path: Path) -> None:
        await log_event(tmp_path, "t", MILESTONE_END, {})
        [entry] = _read_entries(tmp_path / ".claude" / "t.jsonl")
        assert set(entry) == {"timestamp", "thread_id", "event_type"}
        assert "payload" not in entry

    async def test_each_entry_is_one_line(self, tmp_path: Path) -> None:
        await log_event(tmp_path, "t", "E", {"text": "multi\nline"})
        raw = (tmp_path / ".claude" / "t.jsonl").read_text(encoding="utf-8")
        assert raw.endswith("\n")
        assert raw.count("\n") == 1
        assert json.loads(raw)["text"] == "multi\nline"

    async def test_timestamp_is_utc_iso8601_with_z_suffix(self, tmp_path: Path) -> None:
        before = datetime.now(timezone.utc)
        await log_event(tmp_path, "t", "E", {})
        after = datetime.now(timezone.utc)

        [entry] = _read_entries(tmp_path / ".claude" / "t.jsonl")
        timestamp = entry["timestamp"]
        assert timestamp.endswith("Z")
        assert "+00:00" not in timestamp
        parsed = datetime.fromisoformat(timestamp[:-1] + "+00:00")
        assert parsed.utcoffset() == timedelta(0)
        assert before <= parsed <= after


class TestPath:
    async def test_writes_to_claude_partition_thread_file(self, tmp_path: Path) -> None:
        await log_event(str(tmp_path), "abc-123", "E", {"k": 1})
        target = tmp_path / ".claude" / "abc-123.jsonl"
        assert target.is_file()
        assert [p.name for p in (tmp_path / ".claude").iterdir()] == ["abc-123.jsonl"]
        assert _read_entries(target)[0]["k"] == 1

    async def test_accepts_path_and_str_project_path(self, tmp_path: Path) -> None:
        await log_event(tmp_path, "t", "E", {"n": 1})
        await log_event(str(tmp_path), "t", "E", {"n": 2})
        entries = _read_entries(tmp_path / ".claude" / "t.jsonl")
        assert [e["n"] for e in entries] == [1, 2]

    async def test_threads_partition_into_separate_files(self, tmp_path: Path) -> None:
        await log_event(tmp_path, "thread-a", "E", {"n": 1})
        await log_event(tmp_path, "thread-b", "E", {"n": 2})
        assert [e["n"] for e in _read_entries(tmp_path / ".claude" / "thread-a.jsonl")] == [1]
        assert [e["n"] for e in _read_entries(tmp_path / ".claude" / "thread-b.jsonl")] == [2]

    async def test_creates_missing_nested_project_directories(self, tmp_path: Path) -> None:
        project_path = tmp_path / "a" / "b"
        assert not (tmp_path / "a").exists()

        await log_event(project_path, "thread-x", "E", {})

        target = tmp_path / "a" / "b" / ".claude" / "thread-x.jsonl"
        assert target.is_file()
        [entry] = _read_entries(target)
        assert entry["event_type"] == "E"
        assert entry["thread_id"] == "thread-x"


class TestErrorHandling:
    async def test_non_serializable_payload_raises_before_disk(self, tmp_path: Path) -> None:
        project_path = tmp_path / "proj"
        with pytest.raises(TypeError):
            await log_event(project_path, "t", "E", {"path": Path("/x")})
        assert not project_path.exists()

    async def test_non_serializable_payload_leaves_existing_log_untouched(self, tmp_path: Path) -> None:
        await log_event(tmp_path, "t", "E", {"n": 1})
        target = tmp_path / ".claude" / "t.jsonl"
        before = target.read_bytes()

        with pytest.raises(TypeError):
            await log_event(tmp_path, "t", "E", {"n": 2, "path": Path("/x")})

        assert target.read_bytes() == before

    async def test_unwritable_partition_suppressed_with_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (tmp_path / ".claude").write_text("not a directory", encoding="utf-8")
        caplog.set_level(logging.WARNING, logger=LOGGER_NAME)

        result = await log_event(tmp_path, "t", MILESTONE_START, {"n": 1})

        assert result is None
        [record] = _dropped_records(caplog)
        assert record.msg == DROPPED_MSG
        event_type, log_dir, exc = record.args
        assert event_type == "MILESTONE_START"
        assert log_dir == tmp_path / ".claude"
        assert isinstance(exc, OSError)
        message = record.getMessage()
        assert message.startswith(f"observability: could not append MILESTONE_START to {tmp_path / '.claude'} (")
        assert message.endswith(") — event dropped")
        assert (tmp_path / ".claude").read_text(encoding="utf-8") == "not a directory"

    async def test_unwritable_thread_file_suppressed_with_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The open() half of the try: the thread file path is a directory.
        (tmp_path / ".claude" / "t.jsonl").mkdir(parents=True)
        caplog.set_level(logging.WARNING, logger=LOGGER_NAME)

        assert await log_event(tmp_path, "t", "E", {}) is None

        [record] = _dropped_records(caplog)
        assert record.args[0] == "E"
        assert record.args[1] == tmp_path / ".claude"
        assert isinstance(record.args[2], OSError)

    async def test_successful_write_emits_no_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.WARNING, logger=LOGGER_NAME)
        assert await log_event(tmp_path, "t", MILESTONE_START, {"n": 1}) is None
        assert _dropped_records(caplog) == []


class TestAppend:
    async def test_sequential_events_append_in_order(self, tmp_path: Path) -> None:
        await log_event(tmp_path, "t", MILESTONE_START, {"milestone_index": 1})
        await log_event(tmp_path, "t", "CUSTOM", {"milestone_index": 1, "note": "mid"})
        await log_event(tmp_path, "t", MILESTONE_END, {"milestone_index": 1, "status": "ok"})

        entries = _read_entries(tmp_path / ".claude" / "t.jsonl")
        assert [e["event_type"] for e in entries] == ["MILESTONE_START", "CUSTOM", "MILESTONE_END"]
        assert entries[1]["note"] == "mid"
        assert entries[2]["status"] == "ok"
        timestamps = [datetime.fromisoformat(e["timestamp"][:-1] + "+00:00") for e in entries]
        assert timestamps == sorted(timestamps)

    async def test_existing_content_is_preserved(self, tmp_path: Path) -> None:
        target = tmp_path / ".claude" / "t.jsonl"
        target.parent.mkdir()
        target.write_text('{"prior": true}\n', encoding="utf-8")

        await log_event(tmp_path, "t", "E", {})

        entries = _read_entries(target)
        assert entries[0] == {"prior": True}
        assert entries[1]["event_type"] == "E"


class TestFacade:
    def test_facade_import_resolves(self) -> None:
        from app.orchestrator import MILESTONE_END as end
        from app.orchestrator import MILESTONE_START as start
        from app.orchestrator import log_event as facade_log_event

        assert facade_log_event is observability.log_event
        assert start == "MILESTONE_START"
        assert end == "MILESTONE_END"

    def test_new_exports_registered_with_absolute_paths(self) -> None:
        lazy = app.orchestrator._LAZY_IMPORTS
        assert M21_LAZY_IMPORTS.items() <= lazy.items()
        for name in M21_LAZY_IMPORTS:
            assert not lazy[name].startswith(".")
            assert name in app.orchestrator.__all__

    def test_no_prior_key_removed(self) -> None:
        assert PRE_M21_LAZY_IMPORT_KEYS <= app.orchestrator._LAZY_IMPORTS.keys()
        for name in PRE_M21_LAZY_IMPORT_KEYS:
            assert app.orchestrator._LAZY_IMPORTS[name] == "app.orchestrator.bootstrap"
