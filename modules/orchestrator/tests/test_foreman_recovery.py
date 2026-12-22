"""Tests for the Foreman's build recovery: classifier, reset parser and wrapper.

``invoke_claude_cli`` and ``asyncio.sleep`` are replaced with fakes, so no CLI
runs and nothing waits.
"""
import asyncio
import logging
from pathlib import Path

import pytest

import app.core.config_loader as config_loader
import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import (
    _CliFailureClass,
    _parse_usage_reset_seconds,
    classify_cli_failure,
)

_OBSERVED_USAGE_LIMIT_MESSAGES = [
    # cde-38-14 cycle-5 SD-04 M20, 2026-06-21 — .ai/foreman_session.log Phase-1 stdout
    "You've hit your session limit \N{MIDDLE DOT} resets 11:20am (America/Merida)",
    # cde-41-7 M18, 2026-09-06T18:11:42Z — .claude/<thread>.jsonl final assistant message
    "You've hit your session limit \N{MIDDLE DOT} resets 2pm (America/Merida)",
]

LIMIT_5S = (1, "", "usage limit. retry-after: 5")
TRANSIENT = (1, "", "API Error: 503")


# --- classifier -------------------------------------------------------------


def test_observed_messages_classify_as_usage_limit():
    for message in _OBSERVED_USAGE_LIMIT_MESSAGES:
        assert classify_cli_failure(1, message, "") is _CliFailureClass.USAGE_LIMIT
    assert not set(_OBSERVED_USAGE_LIMIT_MESSAGES) & set(
        foreman._CLI_USAGE_LIMIT_SIGNATURES
    )


class TestClassification:
    def test_failure_class_values(self):
        assert issubclass(_CliFailureClass, str)
        assert {member.name: member.value for member in _CliFailureClass} == {
            "TRANSIENT_API": "transient_api",
            "USAGE_LIMIT": "usage_limit",
            "FATAL": "fatal",
        }

    def test_signature_arity(self):
        assert len(foreman._CLI_USAGE_LIMIT_SIGNATURES) == 12
        assert len(foreman._CLI_TRANSIENT_API_SIGNATURES) == 14

    def test_signature_literals(self):
        assert foreman._CLI_USAGE_LIMIT_SIGNATURES == (
            "usage limit", "usage_limit", "session limit", "rate limit",
            "rate_limit", "429", "too many requests", "quota", "limit reached",
            "resets at", "reset at", "try again later",
        )
        assert foreman._CLI_TRANSIENT_API_SIGNATURES == (
            "overloaded", "internal server error", "500 ", "502", "503", "504",
            "bad gateway", "service unavailable", "gateway timeout",
            "connection reset", "connection error", "econnreset",
            "temporarily unavailable", "api error",
        )

    def test_connection_reset_is_transient_not_usage(self):
        result = classify_cli_failure(1, "", "connection reset by peer")
        assert result is _CliFailureClass.TRANSIENT_API

    def test_git_reset_prose_is_fatal(self):
        result = classify_cli_failure(
            1, "I ran git reset to unstage the file, then the test failed.", ""
        )
        assert result is _CliFailureClass.FATAL

    def test_transient_signature(self):
        result = classify_cli_failure(1, "", "API Error: 503")
        assert result is _CliFailureClass.TRANSIENT_API

    def test_unrecognized_nonzero_is_fatal(self):
        result = classify_cli_failure(2, "out", "something broke")
        assert result is _CliFailureClass.FATAL

    def test_usage_beats_transient(self):
        result = classify_cli_failure(1, "API Error: 429", "overloaded")
        assert result is _CliFailureClass.USAGE_LIMIT

    def test_case_is_ignored(self):
        assert (
            classify_cli_failure(1, "", "Usage Limit Reached")
            is _CliFailureClass.USAGE_LIMIT
        )
        assert (
            classify_cli_failure(1, "", "API Overloaded")
            is _CliFailureClass.TRANSIENT_API
        )

    def test_token_count_is_not_an_http_status(self):
        assert (
            classify_cli_failure(1, "", "used 5000 tokens") is _CliFailureClass.FATAL
        )
        assert (
            classify_cli_failure(1, "", "HTTP 500 from upstream")
            is _CliFailureClass.TRANSIENT_API
        )

    def test_returncode_zero_is_fatal_whatever_the_text(self):
        result = classify_cli_failure(0, "usage limit", "overloaded")
        assert result is _CliFailureClass.FATAL

    def test_stdout_is_bounded_to_its_tail(self):
        assert foreman._CLI_CLASSIFY_STDOUT_TAIL_CHARS == 500
        assert (
            classify_cli_failure(1, "usage limit" + "x" * 600, "")
            is _CliFailureClass.FATAL
        )
        assert (
            classify_cli_failure(1, "x" * 600 + "usage limit", "")
            is _CliFailureClass.USAGE_LIMIT
        )
        assert (
            classify_cli_failure(1, "x" * 600, "usage limit" + "x" * 600)
            is _CliFailureClass.USAGE_LIMIT
        )


# --- reset parser -----------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("1094 passed in 2.38s", None),
        ("===== 1110 passed, 3 warnings in 41.20s =====", None),
        ("retry-after: 120", 120),
        ("Retry-After 120", 120),
        ("retry after: 90", 90),
        ("retry-after 45", 45),
        ("retry-after: 5 minutes", 5),
        ("try again in0s", None),
        ("resets in30 minutes", None),
        ("try again in 5 minutes", 300),
        ("resets in 1 hour", None),
        ("resets in 2 h", 7200),
        ("resets in 2 hours", 7200),
        ("Resets in 2 Hours", 7200),
        ("reset in 30 secs", 30),
        ("available in 3 min", 180),
        ("try again in 5 minutes; retry-after: 120", 120),
        ("\N{HORIZONTAL ELLIPSIS}session limit \N{MIDDLE DOT} resets 2pm (America/Merida)", None),
    ],
)
def test_parse_reset_seconds(text, expected):
    assert _parse_usage_reset_seconds(text) == expected


@pytest.mark.parametrize(
    "unit, multiplier",
    [
        ("s", 1), ("sec", 1), ("secs", 1), ("seconds", 1),
        ("m", 60), ("min", 60), ("mins", 60), ("minutes", 60),
        ("h", 3600), ("hr", 3600), ("hrs", 3600), ("hours", 3600),
    ],
)
def test_parse_each_unit(unit, multiplier):
    assert _parse_usage_reset_seconds(f"try again in 2 {unit}") == 2 * multiplier


def test_parse_reads_stderr():
    assert _parse_usage_reset_seconds("", "retry-after: 7") == 7


def test_parse_tail_bound():
    assert _parse_usage_reset_seconds("try again in 5 minutes ") == 300
    assert _parse_usage_reset_seconds("try again in 5 minutes " + "x" * 600) is None


# --- recovery wrapper -------------------------------------------------------


class Harness:
    """Scripted CLI results, with one ordered record of logs and sleeps."""

    def __init__(self):
        self.results = []
        self.calls = []
        self.sleeps = []
        self.record = []

    async def invoke(self, **kwargs):
        self.calls.append(kwargs)
        result = self.results[len(self.calls) - 1]
        if isinstance(result, BaseException):
            raise result
        return result

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.record.append(f"sleep:{seconds}")

    async def run(self, project_path, *, retry_max=3, cap_minutes=60, **overrides):
        arguments = {
            "project_path": project_path,
            "milestone_number": 7,
            "phase": 2,
            "model": "model-x",
            "timeout": 99,
            "recovery": config_loader.RecoveryConfig(retry_max, 10, cap_minutes),
        }
        arguments.update(overrides)
        return await foreman._invoke_with_recovery("do it", **arguments)


class RecordingHandler(logging.Handler):
    def __init__(self, record):
        super().__init__(level=logging.WARNING)
        self.record = record

    def emit(self, log_record):
        self.record.append(log_record.getMessage())


@pytest.fixture
def harness(monkeypatch):
    harness = Harness()
    monkeypatch.setattr(foreman.tools, "invoke_claude_cli", harness.invoke)
    monkeypatch.setattr(foreman.asyncio, "sleep", harness.sleep)
    handler = RecordingHandler(harness.record)
    foreman.logger.addHandler(handler)
    yield harness
    foreman.logger.removeHandler(handler)


def error_messages(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]


async def test_success_first_try(harness, tmp_path):
    harness.results = [(0, "out", "err")]
    assert await harness.run(tmp_path) == (0, "out", "err", False)
    assert len(harness.calls) == 1
    assert harness.sleeps == []


async def test_fatal_is_not_retried(harness, tmp_path):
    harness.results = [(3, "out", "boom")]
    assert await harness.run(tmp_path) == (3, "out", "boom", False)
    assert len(harness.calls) == 1
    assert harness.sleeps == []


@pytest.mark.parametrize("effort", ["high", None])
async def test_cli_arguments_are_all_keywords(harness, tmp_path, effort):
    # The fake takes keywords only, so a positional argument raises TypeError.
    harness.results = [(0, "", "")]
    overrides = {} if effort is None else {"effort": effort}
    await harness.run(tmp_path, **overrides)
    assert harness.calls == [
        {
            "prompt": "do it",
            "project_path": str(tmp_path),
            "model": "model-x",
            "timeout": 99,
            "effort": effort,
            "persona_file": str(
                tmp_path / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md"
            ),
        }
    ]


async def test_every_call_gets_the_persona_path(harness, tmp_path):
    harness.results = [TRANSIENT, LIMIT_5S, (0, "", "")]
    await harness.run(tmp_path)
    expected = str(tmp_path / foreman._CODING_PERSONA_RELPATH)
    assert [call["persona_file"] for call in harness.calls] == [expected] * 3
    assert isinstance(foreman._CODING_PERSONA_RELPATH, Path)


async def test_missing_persona_propagates(harness, tmp_path):
    harness.results = [FileNotFoundError("coding-agent persona not found: x")]
    with pytest.raises(FileNotFoundError):
        await harness.run(tmp_path)
    assert len(harness.calls) == 1
    assert harness.sleeps == []


async def test_timeout_propagates(harness, tmp_path):
    harness.results = [asyncio.TimeoutError()]
    with pytest.raises(asyncio.TimeoutError):
        await harness.run(tmp_path)
    assert len(harness.calls) == 1
    assert harness.sleeps == []


async def test_transient_then_success_logs_before_sleeping(harness, tmp_path):
    harness.results = [TRANSIENT, (0, "ok", "")]
    assert await harness.run(tmp_path) == (0, "ok", "", False)
    assert harness.record == [
        "MILESTONE 7 Phase 2 transient API error (rc=1). Retrying in 10s "
        "(attempt 1/3)...",
        "sleep:10",
    ]


async def test_transient_exhausted(harness, tmp_path, caplog):
    harness.results = [TRANSIENT] * 4
    assert await harness.run(tmp_path) == (1, "", "API Error: 503", False)
    assert harness.sleeps == [10, 30, 90]
    assert len(harness.calls) == 4
    assert error_messages(caplog) == []


async def test_waitable_usage_limit_logs_before_sleep_then_retries(harness, tmp_path):
    harness.results = [(1, "", "usage limit. retry-after: 30"), (0, "ok", "")]
    assert await harness.run(tmp_path) == (0, "ok", "", False)
    assert harness.record == [
        "MILESTONE 7 Phase 2 usage limit detected. Waiting 45s (cycle 1/2)...",
        "sleep:45",
    ]


async def test_usage_wait_cycles_are_bounded(harness, tmp_path, caplog):
    harness.results = [LIMIT_5S] * 3
    assert await harness.run(tmp_path) == (1, "", "usage limit. retry-after: 5", True)
    assert harness.sleeps == [20, 20]
    assert len(harness.calls) == 3
    assert len(error_messages(caplog)) == 1
    assert "FOREMAN PAUSED (usage limit)" in error_messages(caplog)[0]


async def test_reset_at_the_cap_waits(harness, tmp_path):
    harness.results = [
        (1, "", "usage limit reached. retry-after: 3600"),
        (0, "ok", ""),
    ]
    assert await harness.run(tmp_path) == (0, "ok", "", False)
    assert harness.sleeps == [3615]
    assert len(harness.calls) == 2


async def test_reset_over_the_cap_pauses_with_the_pinned_banner(
    harness, tmp_path, caplog
):
    harness.results = [(1, "", "usage limit reached. retry-after: 3601")]
    result = await harness.run(tmp_path)
    assert result == (1, "", "usage limit reached. retry-after: 3601", True)
    assert harness.sleeps == []
    assert error_messages(caplog) == [
        "===== FOREMAN PAUSED (usage limit) \N{EM DASH} milestone 7 Phase 2 ===== "
        "reset=3601s cap=3600s. Cursor NOT advanced; re-run the Foreman to resume "
        "from milestone 7. ======"
    ]


async def test_unparseable_window_reports_unknown(harness, tmp_path, caplog):
    harness.results = [(1, _OBSERVED_USAGE_LIMIT_MESSAGES[1], "")]
    assert (await harness.run(tmp_path))[3] is True
    assert harness.sleeps == []
    (banner,) = error_messages(caplog)
    assert "reset=unknown " in banner
    assert "reset=None" not in banner


async def test_pause_emits_no_event(harness, tmp_path, monkeypatch):
    events = []

    async def record_event(*args, **kwargs):
        events.append((args, kwargs))

    monkeypatch.setattr(foreman.observability, "log_event", record_event)
    harness.results = [(1, "", "usage limit reached. retry-after: 3601")]
    assert (await harness.run(tmp_path))[3] is True
    assert events == []


@pytest.mark.parametrize(
    "results, retry_max, sleeps, paused",
    [
        ([TRANSIENT, LIMIT_5S, TRANSIENT], 1, [10, 20], False),
        ([LIMIT_5S, TRANSIENT, LIMIT_5S, TRANSIENT], 1, [20, 10, 20], False),
        (
            [LIMIT_5S, TRANSIENT, LIMIT_5S, TRANSIENT, LIMIT_5S],
            3,
            [20, 10, 20, 30],
            True,
        ),
    ],
)
async def test_budgets_are_independent(
    harness, tmp_path, results, retry_max, sleeps, paused
):
    harness.results = results
    result = await harness.run(tmp_path, retry_max=retry_max)
    assert result == (*results[-1], paused)
    assert len(harness.calls) == len(results)
    assert harness.sleeps == sleeps
