"""Tests for the Foreman's build recovery. The CLI and `asyncio.sleep` are faked."""

import asyncio
import logging
from enum import Enum
from pathlib import Path

import pytest

import app.orchestrator.foreman as foreman
from app.core.config_loader import RecoveryConfig
from app.orchestrator.foreman import _CliFailureClass

USAGE = _CliFailureClass.USAGE_LIMIT
TRANSIENT = _CliFailureClass.TRANSIENT_API
FATAL = _CliFailureClass.FATAL

OK = (0, "ok", "")
TRANSIENT_RESULT = (1, "", "API Error: 503")
SHORT_LIMIT = (1, "", "usage limit. retry-after: 5")

_OBSERVED_USAGE_LIMIT_MESSAGES = [
    # cde-38-14 cycle-5 SD-04 M20, 2026-06-21 — .ai/foreman_session.log Phase-1 stdout
    "You've hit your session limit \N{MIDDLE DOT} resets 11:20am (America/Merida)",
    # cde-41-7 M18, 2026-09-06T18:11:42Z — .claude/<thread>.jsonl final assistant message
    "You've hit your session limit \N{MIDDLE DOT} resets 2pm (America/Merida)",
]


class FakeCli:
    """Returns the queued results in order; accepts keyword arguments only."""

    def __init__(self, events, *results):
        self.events = events
        self.results = list(results)
        self.calls: list[dict] = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        self.events.append("cli")
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


class _Recorder(logging.Handler):
    def __init__(self, events):
        super().__init__(level=logging.WARNING)
        self.events = events

    def emit(self, record):
        self.events.append("log")


@pytest.fixture
def events(monkeypatch):
    """One ordered record of CLI calls, log records and sleeps."""
    recorded: list[str] = []

    async def fake_sleep(seconds):
        recorded.append(f"sleep:{seconds}")

    monkeypatch.setattr(foreman.asyncio, "sleep", fake_sleep)
    handler = _Recorder(recorded)
    foreman.logger.addHandler(handler)
    yield recorded
    foreman.logger.removeHandler(handler)


@pytest.fixture
def cli(monkeypatch, events):
    def install(*results):
        fake = FakeCli(events, *results)
        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", fake)
        return fake

    return install


def sleeps(events):
    return [int(e.removeprefix("sleep:")) for e in events if e.startswith("sleep:")]


def messages(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level]


async def invoke(api_retry_max=3, cap_minutes=60, **overrides):
    arguments = {
        "project_path": Path("/projects/demo"),
        "milestone_number": 7,
        "phase": 2,
        "model": "some-model",
        "timeout": 900,
        "recovery": RecoveryConfig(
            api_retry_max=api_retry_max,
            api_retry_base_delay_seconds=10,
            usage_limit_wait_cap_minutes=cap_minutes,
        ),
    }
    arguments.update(overrides)
    return await foreman._invoke_with_recovery("do the work", **arguments)


class TestClassification:
    def test_failure_class_members(self):
        assert issubclass(_CliFailureClass, str) and issubclass(_CliFailureClass, Enum)
        assert {member.name: member.value for member in _CliFailureClass} == {
            "TRANSIENT_API": "transient_api",
            "USAGE_LIMIT": "usage_limit",
            "FATAL": "fatal",
        }

    def test_signature_arity(self):
        assert len(foreman._CLI_USAGE_LIMIT_SIGNATURES) == 12
        assert len(foreman._CLI_TRANSIENT_API_SIGNATURES) == 14

    @pytest.mark.parametrize(
        "message",
        [
            "the usage limit applies",
            "error: usage_limit",
            "your session limit applies",
            "rate limit hit",
            "error: rate_limit_error",
            "Too many requests",
            "quota exceeded",
            "limit reached",
            "the window resets at 2pm",
            "it will reset at 2pm",
            "try again later",
        ],
    )
    def test_usage_signature(self, message):
        assert foreman.classify_cli_failure(1, "", message) is USAGE

    @pytest.mark.parametrize(
        "message",
        [
            "model overloaded",
            "Internal Server Error",
            "HTTP 504",
            "Bad Gateway",
            "Service Unavailable",
            "Gateway Timeout",
            "connection reset by peer",
            "connection error",
            "ECONNRESET",
            "temporarily unavailable",
            "API Error",
        ],
    )
    def test_each_transient_signature(self, message):
        assert foreman.classify_cli_failure(1, "", message) is TRANSIENT

    def test_connection_reset_is_transient_not_usage(self):
        assert foreman.classify_cli_failure(1, "", "connection reset") is TRANSIENT

    def test_transient_signature(self):
        assert foreman.classify_cli_failure(1, "", "API Error: 503") is TRANSIENT

    def test_git_reset_prose_is_fatal(self):
        message = "I ran git reset to drop the staged file."
        assert foreman.classify_cli_failure(1, message, "") is FATAL

    def test_zero_exit_is_fatal_before_the_haystack(self):
        assert foreman.classify_cli_failure(0, "usage limit", "overloaded") is FATAL

    def test_usage_is_matched_before_transient(self):
        result = foreman.classify_cli_failure(1, "", "API Error: rate limit")
        assert result is USAGE

    def test_stdout_is_bounded_to_its_tail(self):
        assert foreman._CLI_CLASSIFY_STDOUT_TAIL_CHARS == 500
        classify = foreman.classify_cli_failure
        assert classify(1, "usage limit" + "x" * 600, "") is FATAL
        assert classify(1, "x" * 600 + "usage limit", "") is USAGE
        assert classify(1, "x" * 600, "usage limit") is USAGE
        assert classify(1, "", "usage limit" + "x" * 600) is USAGE

    def test_the_haystack_is_lowercased(self):
        classify = foreman.classify_cli_failure
        assert classify(1, "", "Usage Limit Reached") is USAGE
        assert classify(1, "", "API Overloaded") is TRANSIENT

    @pytest.mark.parametrize(
        "message",
        [
            "1429 passed",
            "1503 passed",
            "1500 passed",
            "429 passed",
            "2 failed, 503 skipped",
            "504 failed in 9s",
            "502 deselected",
            "test_x.py:429: AssertionError",
            "foreman.py:12:503: E501",
            "line 503",
            "lines 503",
            "0.503s",
            "ratio 0.503",
            "1429 tokens",
            "4290 tokens",
            "503.5 MB",
            "a4290fe",
            "used 5000 tokens",
            "\N{LATIN SMALL LETTER E WITH ACUTE}429",
            "429\N{LATIN SMALL LETTER E WITH ACUTE}",
            "a/.env:429",
        ],
    )
    def test_a_number_that_is_not_a_status_code(self, message):
        assert foreman.classify_cli_failure(1, message, "") is FATAL
        assert foreman.classify_cli_failure(1, "", message) is FATAL

    @pytest.mark.parametrize(
        "message",
        [
            "HTTP 429",
            "error.status_code:429",
            "HTTP 429.",
            '{"status":429}',
            "HTTP 429\nfailed to respond",
            "1429 passed, then HTTP 429",
            "x.py:429: raised on HTTP 429",
            "done.\n429",
            "see foo.py:\n429",
        ],
    )
    def test_429_as_a_status_code(self, message):
        assert foreman.classify_cli_failure(1, message, "") is USAGE

    def test_a_code_starting_stdout_has_nothing_before_it(self):
        assert foreman.classify_cli_failure(1, "429", "some warning") is USAGE

    @pytest.mark.parametrize(
        "message",
        [
            "API Error: 503",
            "upstream (503)",
            "HTTP 500 from upstream",
            "x.py:429: raised on HTTP 502",
            "done\n503 upstream",
            "on line \n503 y",
        ],
    )
    def test_transient_status_code(self, message):
        assert foreman.classify_cli_failure(1, message, "") is TRANSIENT

    def test_observed_messages_classify_as_usage_limit(self):
        for message in _OBSERVED_USAGE_LIMIT_MESSAGES:
            assert foreman.classify_cli_failure(1, message, "") is USAGE
        assert not set(_OBSERVED_USAGE_LIMIT_MESSAGES) & set(
            foreman._CLI_USAGE_LIMIT_SIGNATURES
        )


class TestResetParsing:
    @pytest.mark.parametrize(
        "text",
        [
            "1094 passed in 2.38s",
            "===== 1110 passed, 3 warnings in 41.20s =====",
            "try again in0s",
            "resets in30 minutes",
            "resets in 1 hour",
            "resets in 1 minute",
            "resets in 1 second",
            _OBSERVED_USAGE_LIMIT_MESSAGES[1],
        ],
    )
    def test_no_window(self, text):
        assert foreman._parse_usage_reset_seconds(text) is None
        assert foreman._parse_usage_reset_seconds("", text) is None

    @pytest.mark.parametrize(
        "text, expected",
        [
            ("retry-after: 120", 120),
            ("Retry-After 120", 120),
            ("retry after: 90", 90),
            ("retry-after 45", 45),
            ("retry-after: 30s", 30),
            ("retry-after: 5 minutes", 5),
            ("try again in 5 minutes", 300),
            ("available in 3 min", 180),
            ("reset in 10 s", 10),
            ("resets in 2 h", 7200),
            ("resets in 2 hours", 7200),
            ("Resets in 2 Hours", 7200),
            ("try again in 5 minutes; retry-after: 120", 120),
        ],
    )
    def test_window(self, text, expected):
        assert foreman._parse_usage_reset_seconds(text) == expected

    @pytest.mark.parametrize(
        "unit, seconds",
        [
            ("s", 1),
            ("sec", 1),
            ("secs", 1),
            ("seconds", 1),
            ("m", 60),
            ("min", 60),
            ("mins", 60),
            ("minutes", 60),
            ("h", 3600),
            ("hr", 3600),
            ("hrs", 3600),
            ("hours", 3600),
        ],
    )
    def test_every_unit(self, unit, seconds):
        assert foreman._parse_usage_reset_seconds(f"try again in 2 {unit}") == 2 * seconds

    def test_stdout_is_bounded_to_its_tail(self):
        parse = foreman._parse_usage_reset_seconds
        assert parse("try again in 5 minutes ") == 300
        assert parse("try again in 5 minutes " + "x" * 600) is None
        assert parse("", "try again in 5 minutes " + "x" * 600) == 300


class TestInvokeWithRecovery:
    async def test_success_on_the_first_try(self, cli, events):
        fake = cli(OK)
        assert await invoke() == (0, "ok", "", False)
        assert len(fake.calls) == 1
        assert sleeps(events) == []

    async def test_fatal_is_not_retried(self, cli, events):
        fake = cli((1, "", "fatal error"))
        assert await invoke() == (1, "", "fatal error", False)
        assert len(fake.calls) == 1
        assert sleeps(events) == []

    @pytest.mark.parametrize("effort", [None, "high"])
    async def test_every_call_passes_all_arguments_by_keyword(self, cli, effort):
        fake = cli(TRANSIENT_RESULT, OK)
        project_path = Path("/projects/demo")
        await invoke(effort=effort)
        expected = {
            "prompt": "do the work",
            "project_path": "/projects/demo",
            "model": "some-model",
            "timeout": 900,
            "effort": effort,
            "persona_file": str(project_path / foreman._CODING_PERSONA_RELPATH),
        }
        assert fake.calls == [expected, expected]
        assert foreman._CODING_PERSONA_RELPATH == Path(
            "blueprints/personas/CLAUDE_CODING_AGENT.md"
        )

    async def test_transient_then_success(self, cli, events):
        cli(TRANSIENT_RESULT, OK)
        assert await invoke() == (0, "ok", "", False)
        assert sleeps(events) == [10]

    async def test_transient_backoff_until_exhausted(self, cli, events, caplog):
        fake = cli(*[TRANSIENT_RESULT] * 4)
        assert await invoke() == (*TRANSIENT_RESULT, False)
        assert len(fake.calls) == 4
        assert sleeps(events) == [10, 30, 90]
        assert events == [
            *["cli", "log", "sleep:10"],
            *["cli", "log", "sleep:30"],
            *["cli", "log", "sleep:90"],
            "cli",
        ]
        assert messages(caplog, logging.WARNING) == [
            f"MILESTONE 7 Phase 2 transient API error (rc=1). Retrying in {delay}s "
            f"(attempt {attempt}/3)..."
            for attempt, delay in ((1, 10), (2, 30), (3, 90))
        ]

    async def test_waitable_usage_limit_logs_before_sleep_then_retries(
        self, cli, events, caplog
    ):
        cli((1, "", "usage limit. retry-after: 30"), OK)
        assert await invoke() == (0, "ok", "", False)
        assert events == ["cli", "log", "sleep:45", "cli"]
        assert messages(caplog, logging.WARNING) == [
            "MILESTONE 7 Phase 2 usage limit detected. Waiting 45s (cycle 1/2)..."
        ]

    async def test_usage_wait_cycles_are_bounded(self, cli, events, caplog):
        fake = cli(*[SHORT_LIMIT] * 3)
        assert await invoke() == (*SHORT_LIMIT, True)
        assert len(fake.calls) == 3
        assert sleeps(events) == [20, 20]
        assert len(messages(caplog, logging.ERROR)) == 1
        assert "FOREMAN PAUSED (usage limit)" in messages(caplog, logging.ERROR)[0]

    async def test_a_window_at_the_cap_is_waited_out(self, cli, events):
        fake = cli((1, "", "usage limit reached. retry-after: 3600"), OK)
        assert await invoke(cap_minutes=60) == (0, "ok", "", False)
        assert sleeps(events) == [3615]
        assert len(fake.calls) == 2

    async def test_a_window_over_the_cap_pauses(self, cli, events, caplog):
        result = (1, "", "usage limit reached. retry-after: 3601")
        cli(result)
        assert await invoke(cap_minutes=60) == (*result, True)
        assert sleeps(events) == []
        assert messages(caplog, logging.ERROR) == [
            "===== FOREMAN PAUSED (usage limit) \N{EM DASH} milestone 7 Phase 2 ===== "
            "reset=3601s cap=3600s. Cursor NOT advanced; re-run the Foreman to resume "
            "from milestone 7. ======"
        ]

    async def test_an_unknown_window_pauses(self, cli, events, caplog):
        result = (1, "", "usage limit reached")
        cli(result)
        assert await invoke() == (*result, True)
        assert sleeps(events) == []
        (banner,) = messages(caplog, logging.ERROR)
        assert "reset=unknown" in banner
        assert "reset=None" not in banner

    async def test_a_pause_emits_no_event(self, cli, monkeypatch):
        logged: list = []

        async def record(*args, **kwargs):
            logged.append((args, kwargs))

        monkeypatch.setattr(foreman.observability, "log_event", record)
        cli((1, "", "usage limit reached"))
        assert (await invoke())[3] is True
        assert logged == []

    async def test_a_missing_persona_propagates(self, cli, events):
        fake = cli(FileNotFoundError("coding-agent persona not found: x"))
        with pytest.raises(FileNotFoundError, match="persona not found"):
            await invoke()
        assert len(fake.calls) == 1
        assert sleeps(events) == []

    async def test_a_timeout_propagates(self, cli, events):
        fake = cli(asyncio.TimeoutError())
        with pytest.raises(asyncio.TimeoutError):
            await invoke()
        assert len(fake.calls) == 1
        assert sleeps(events) == []

    @pytest.mark.parametrize(
        "api_retry_max, results, expected_sleeps, paused",
        [
            (1, [TRANSIENT_RESULT, SHORT_LIMIT, TRANSIENT_RESULT], [10, 20], False),
            (
                1,
                [SHORT_LIMIT, TRANSIENT_RESULT, SHORT_LIMIT, TRANSIENT_RESULT],
                [20, 10, 20],
                False,
            ),
            (
                3,
                [SHORT_LIMIT, TRANSIENT_RESULT] * 2 + [SHORT_LIMIT],
                [20, 10, 20, 30],
                True,
            ),
        ],
    )
    async def test_the_two_budgets_are_independent(
        self, cli, events, api_retry_max, results, expected_sleeps, paused
    ):
        fake = cli(*results)
        assert await invoke(api_retry_max=api_retry_max) == (*results[-1], paused)
        assert len(fake.calls) == len(results)
        assert sleeps(events) == expected_sleeps
