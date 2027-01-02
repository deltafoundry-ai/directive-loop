"""Tests for the Foreman's build-recovery helpers."""

import asyncio
import logging
import re
from pathlib import Path

import pytest

import app.core.config_loader as config_loader
import app.core.tools as tools
import app.orchestrator.foreman as foreman
import app.orchestrator.observability as observability

USAGE = foreman._CliFailureClass.USAGE_LIMIT
TRANSIENT = foreman._CliFailureClass.TRANSIENT_API
FATAL = foreman._CliFailureClass.FATAL

# Messages the CLI really printed. Each entry keeps the comment naming its source.
_OBSERVED_USAGE_LIMIT_MESSAGES = [
    # cde-38-14 cycle-5 SD-04 M20, 2026-06-21 — .ai/foreman_session.log Phase-1 stdout
    "You've hit your session limit \N{MIDDLE DOT} resets 11:20am (America/Merida)",
    # cde-41-7 M18, 2026-09-06T18:11:42Z — .claude/<thread>.jsonl final assistant message
    "You've hit your session limit \N{MIDDLE DOT} resets 2pm (America/Merida)",
]

E_ACUTE = "\N{LATIN SMALL LETTER E WITH ACUTE}"

OK = (0, "ok", "")
TRANSIENT_RESULT = (1, "", "overloaded")
USAGE_RESULT = (1, "", "usage limit. retry-after: 5")


def test_observed_messages_classify_as_usage_limit():
    for message in _OBSERVED_USAGE_LIMIT_MESSAGES:
        assert foreman.classify_cli_failure(1, message, "") is USAGE
    # Weak guard: catches only a signature fragment pasted in as a "message".
    assert set(_OBSERVED_USAGE_LIMIT_MESSAGES).isdisjoint(
        foreman._CLI_USAGE_LIMIT_SIGNATURES
    )


def test_failure_class_members():
    members = {m.name: m.value for m in foreman._CliFailureClass}
    assert members == {
        "TRANSIENT_API": "transient_api",
        "USAGE_LIMIT": "usage_limit",
        "FATAL": "fatal",
    }
    assert issubclass(foreman._CliFailureClass, str)


def test_recovery_constants():
    assert foreman._CLI_CLASSIFY_STDOUT_TAIL_CHARS == 500
    assert foreman._USAGE_WAIT_BUFFER_SECONDS == 15
    assert foreman._USAGE_WAIT_MAX_CYCLES == 2
    assert isinstance(foreman._CODING_PERSONA_RELPATH, Path)
    assert foreman._CODING_PERSONA_RELPATH == Path(
        "blueprints/personas/CLAUDE_CODING_AGENT.md"
    )
    assert foreman._CLI_USAGE_LIMIT_SIGNATURES == (
        "usage limit",
        "usage_limit",
        "session limit",
        "rate limit",
        "rate_limit",
        "429",
        "too many requests",
        "quota",
        "limit reached",
        "resets at",
        "reset at",
        "try again later",
    )
    assert foreman._CLI_TRANSIENT_API_SIGNATURES == (
        "overloaded",
        "internal server error",
        "500 ",
        "502",
        "503",
        "504",
        "bad gateway",
        "service unavailable",
        "gateway timeout",
        "connection reset",
        "connection error",
        "econnreset",
        "temporarily unavailable",
        "api error",
    )


def test_unit_table_and_reset_patterns():
    assert foreman._UNIT_SECONDS == {
        "s": 1,
        "sec": 1,
        "secs": 1,
        "seconds": 1,
        "m": 60,
        "min": 60,
        "mins": 60,
        "minutes": 60,
        "h": 3600,
        "hr": 3600,
        "hrs": 3600,
        "hours": 3600,
    }
    assert foreman._UNIT_ALTERNATION == "|".join(
        sorted(foreman._UNIT_SECONDS, key=len, reverse=True)
    )
    retry_after, relative = foreman._USAGE_RESET_PATTERNS
    assert retry_after.pattern.startswith(r"retry[- ]after[:\s]+")
    assert relative.pattern.startswith("(?:try again|resets?|available|reset)")
    assert retry_after.flags & re.IGNORECASE
    assert relative.flags & re.IGNORECASE


class TestClassification:
    def test_signature_arity(self):
        assert len(foreman._CLI_USAGE_LIMIT_SIGNATURES) == 12
        assert len(foreman._CLI_TRANSIENT_API_SIGNATURES) == 14

    def test_connection_reset_is_transient_not_usage(self):
        assert foreman.classify_cli_failure(1, "", "connection reset") is TRANSIENT
        assert (
            foreman.classify_cli_failure(1, "", "connection reset by peer")
            is not USAGE
        )

    def test_transient_signature(self):
        assert foreman.classify_cli_failure(1, "", "API Error: 503") is TRANSIENT

    def test_git_reset_prose_is_fatal(self):
        prose = "I ran git reset --hard and the tree is clean again."
        assert foreman.classify_cli_failure(1, prose, "") is FATAL

    def test_zero_exit_is_fatal_whatever_the_output(self):
        assert foreman.classify_cli_failure(0, "usage limit", "overloaded") is FATAL

    def test_unrecognized_failure_is_fatal(self):
        assert foreman.classify_cli_failure(1, "tests failed", "boom") is FATAL

    def test_usage_limit_beats_transient(self):
        assert (
            foreman.classify_cli_failure(1, "usage limit", "overloaded") is USAGE
        )
        assert (
            foreman.classify_cli_failure(1, "overloaded", "usage limit") is USAGE
        )

    def test_haystack_is_lowercased(self):
        assert foreman.classify_cli_failure(1, "", "Usage Limit Reached") is USAGE
        assert foreman.classify_cli_failure(1, "", "API Overloaded") is TRANSIENT

    def test_only_the_stdout_tail_is_read(self):
        assert (
            foreman.classify_cli_failure(1, "usage limit" + "x" * 600, "") is FATAL
        )
        assert (
            foreman.classify_cli_failure(1, "x" * 600 + "usage limit", "") is USAGE
        )
        assert (
            foreman.classify_cli_failure(1, "", "usage limit" + "x" * 600) is USAGE
        )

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
    def test_each_usage_signature(self, message):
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


NUMERIC_FATAL = [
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
    "0.503s",
    "ratio 0.503",
    "1429 tokens",
    "4290 tokens",
    "503.5 MB",
    "a4290fe",
    "used 5000 tokens",
    E_ACUTE + "429",
    "429" + E_ACUTE,
    "a/.env:429",
    "HTTP 500",
]

NUMERIC_USAGE = [
    "HTTP 429",
    "error.status_code:429",
    "HTTP 429.",
    '{"status":429}',
    "HTTP 429\nfailed to respond",
    "1429 passed, then HTTP 429",
    "x.py:429: raised on HTTP 429",
    "done.\n429",
    "see foo.py:\n429",
]

NUMERIC_TRANSIENT = [
    "API Error: 503",
    "upstream (503)",
    "HTTP 500 from upstream",
    "x.py:429: raised on HTTP 502",
    "done\n503 upstream",
    "on line \n503 y",
    "deadline 504",
    "pipeline 503",
]


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize(
    "message,expected",
    [(m, FATAL) for m in NUMERIC_FATAL]
    + [(m, USAGE) for m in NUMERIC_USAGE]
    + [(m, TRANSIENT) for m in NUMERIC_TRANSIENT],
)
def test_numeric_signature(message, expected, stream):
    output = {"stdout": "", "stderr": "", stream: message}
    assert foreman.classify_cli_failure(1, **output) is expected


def test_code_starting_stdout_ignores_the_end_of_stderr():
    assert foreman.classify_cli_failure(1, "429", "some warning") is USAGE


class TestParseUsageReset:
    @pytest.mark.parametrize(
        "summary",
        [
            "1094 passed in 2.38s",
            "===== 1110 passed, 3 warnings in 41.20s =====",
        ],
    )
    def test_pytest_summary_in_the_tail_is_not_a_window(self, summary):
        stdout = "x" * 600 + "\n" + summary
        assert foreman._parse_usage_reset_seconds(stdout) is None

    @pytest.mark.parametrize(
        "message,expected",
        [
            ("retry-after: 120", 120),
            ("Retry-After 120", 120),
            ("retry after: 90", 90),
            ("retry-after 45", 45),
            ("retry-after: 5 minutes", 5),
            ("try again in0s", None),
            ("resets in30 minutes", None),
            ("try again in 5 minutes; retry-after: 120", 120),
            ("try again in 5 minutes", 300),
            ("resets in 1 hour", None),
            ("resets in 2 h", 7200),
            ("resets in 2 hours", 7200),
            ("Resets in 2 Hours", 7200),
            ("You've hit your session limit \N{MIDDLE DOT} resets 2pm "
             "(America/Merida)", None),
        ],
    )
    def test_values(self, message, expected):
        assert foreman._parse_usage_reset_seconds(message) == expected
        assert foreman._parse_usage_reset_seconds("", message) == expected

    @pytest.mark.parametrize(
        "unit,expected",
        [
            ("s", 2),
            ("sec", 2),
            ("secs", 2),
            ("seconds", 2),
            ("m", 120),
            ("min", 120),
            ("mins", 120),
            ("minutes", 120),
            ("h", 7200),
            ("hr", 7200),
            ("hrs", 7200),
            ("hours", 7200),
        ],
    )
    def test_every_unit(self, unit, expected):
        message = f"try again in 2 {unit}"
        assert foreman._parse_usage_reset_seconds(message) == expected

    def test_only_the_stdout_tail_is_read(self):
        message = "try again in 5 minutes "
        assert foreman._parse_usage_reset_seconds(message) == 300
        assert foreman._parse_usage_reset_seconds(message + "x" * 600) is None


class FakeCli:
    """Stand in for the CLI; takes keyword arguments only."""

    def __init__(self, results):
        self.results = list(results)
        self.calls = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


@pytest.fixture
def sleeps(monkeypatch):
    recorded = []

    async def fake_sleep(delay):
        recorded.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return recorded


@pytest.fixture
def invoke(monkeypatch, tmp_path):
    """Run the wrapper against scripted CLI results; return ``(outcome, cli)``."""

    async def run(
        results,
        *,
        api_retry_max=3,
        cap_minutes=60,
        milestone_number=7,
        phase=2,
        **extra,
    ):
        cli = results if isinstance(results, FakeCli) else FakeCli(results)
        monkeypatch.setattr(tools, "invoke_claude_cli", cli)
        outcome = await foreman._invoke_with_recovery(
            "do the work",
            project_path=tmp_path,
            milestone_number=milestone_number,
            phase=phase,
            model="some-model",
            timeout=99,
            recovery=config_loader.RecoveryConfig(api_retry_max, 10, cap_minutes),
            **extra,
        )
        return outcome, cli

    return run


def messages(caplog, level):
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == foreman.__name__ and r.levelno == level
    ]


class TestInvokeWithRecovery:
    async def test_success_on_the_first_try(self, invoke, sleeps):
        outcome, cli = await invoke([OK])

        assert outcome == (0, "ok", "", False)
        assert len(cli.calls) == 1
        assert sleeps == []

    @pytest.mark.parametrize("stderr", ["boom", "retry-after: 30"])
    async def test_fatal_returns_at_once(self, invoke, sleeps, stderr):
        outcome, cli = await invoke([(3, "out", stderr)])

        assert outcome == (3, "out", stderr, False)
        assert len(cli.calls) == 1
        assert sleeps == []

    async def test_transient_then_success(self, invoke, sleeps):
        outcome, cli = await invoke([TRANSIENT_RESULT, OK])

        assert outcome == (0, "ok", "", False)
        assert len(cli.calls) == 2
        assert sleeps == [10]

    async def test_transient_exhausted(self, invoke, sleeps, caplog):
        failure = (4, "", "overloaded SECRET-DETAIL")

        outcome, cli = await invoke([failure] * 4)

        assert outcome == (*failure, False)
        assert len(cli.calls) == 4
        assert sleeps == [10, 30, 90]
        assert messages(caplog, logging.WARNING) == [
            "MILESTONE 7 Phase 2 transient API error (rc=4). "
            f"Retrying in {delay}s (attempt {attempt}/3)..."
            for attempt, delay in ((1, 10), (2, 30), (3, 90))
        ]

    async def test_waitable_usage_limit_logs_before_sleep_then_retries(
        self, invoke, monkeypatch
    ):
        record = []

        class Recorder(logging.Handler):
            def emit(self, log_record):
                record.append(log_record.getMessage())

        async def fake_sleep(delay):
            record.append(f"sleep:{delay}")

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        handler = Recorder()
        foreman.logger.addHandler(handler)
        try:
            outcome, cli = await invoke(
                [(1, "", "usage limit. retry-after: 30"), OK]
            )
        finally:
            foreman.logger.removeHandler(handler)

        assert outcome == (0, "ok", "", False)
        assert record == [
            "MILESTONE 7 Phase 2 usage limit detected. "
            "Waiting 45s (cycle 1/2)...",
            "sleep:45",
        ]

    async def test_wait_cycles_are_bounded(self, invoke, sleeps, caplog):
        outcome, cli = await invoke([USAGE_RESULT] * 3)

        assert outcome == (*USAGE_RESULT, True)
        assert len(cli.calls) == 3
        assert sleeps == [20, 20]
        (banner,) = messages(caplog, logging.ERROR)
        assert "FOREMAN PAUSED (usage limit)" in banner
        assert "reset=5s cap=3600s" in banner

    async def test_a_reset_at_the_cap_is_waited_out(self, invoke, sleeps):
        outcome, cli = await invoke(
            [(1, "", "usage limit reached. retry-after: 3600"), OK]
        )

        assert outcome == (0, "ok", "", False)
        assert len(cli.calls) == 2
        assert sleeps == [3615]

    async def test_a_reset_over_the_cap_pauses(self, invoke, sleeps, caplog):
        failure = (1, "", "usage limit reached. retry-after: 3601")

        outcome, cli = await invoke([failure], milestone_number=7, phase=2)

        assert outcome == (*failure, True)
        assert sleeps == []
        assert messages(caplog, logging.ERROR) == [
            "===== FOREMAN PAUSED (usage limit) \N{EM DASH} milestone 7 Phase 2 "
            "===== reset=3601s cap=3600s. Cursor NOT advanced; re-run the "
            "Foreman to resume from milestone 7. ======"
        ]

    async def test_an_unknown_reset_pauses(self, invoke, sleeps, caplog):
        outcome, cli = await invoke([(1, "", "usage limit reached")])

        assert outcome[3] is True
        assert sleeps == []
        (banner,) = messages(caplog, logging.ERROR)
        assert "reset=unknown" in banner
        assert "reset=None" not in banner

    async def test_a_pause_emits_no_event(self, invoke, sleeps, monkeypatch):
        events = []

        async def record_event(*args, **kwargs):
            events.append((args, kwargs))

        monkeypatch.setattr(observability, "log_event", record_event)

        outcome, _ = await invoke([(1, "", "usage limit reached")])

        assert outcome[3] is True
        assert events == []

    async def test_budgets_transient_usage_transient(self, invoke, sleeps):
        last = (5, "", "overloaded")

        outcome, cli = await invoke(
            [TRANSIENT_RESULT, USAGE_RESULT, last], api_retry_max=1
        )

        assert len(cli.calls) == 3
        assert sleeps == [10, 20]
        assert outcome == (*last, False)

    async def test_budgets_usage_transient_alternating(self, invoke, sleeps):
        last = (5, "", "overloaded")

        outcome, cli = await invoke(
            [USAGE_RESULT, TRANSIENT_RESULT, USAGE_RESULT, last], api_retry_max=1
        )

        assert len(cli.calls) == 4
        assert sleeps == [20, 10, 20]
        assert outcome == (*last, False)

    async def test_budgets_never_reset(self, invoke, sleeps):
        outcome, cli = await invoke(
            [
                USAGE_RESULT,
                TRANSIENT_RESULT,
                USAGE_RESULT,
                TRANSIENT_RESULT,
                USAGE_RESULT,
            ],
            api_retry_max=3,
        )

        assert len(cli.calls) == 5
        assert sleeps == [20, 10, 20, 30]
        assert outcome == (*USAGE_RESULT, True)

    @pytest.mark.parametrize("effort", ["high", None])
    async def test_every_cli_call_is_by_keyword(
        self, invoke, sleeps, tmp_path, effort
    ):
        extra = {} if effort is None else {"effort": effort}

        _, cli = await invoke([TRANSIENT_RESULT, OK], **extra)

        persona = tmp_path / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md"
        expected = {
            "prompt": "do the work",
            "project_path": str(tmp_path),
            "model": "some-model",
            "timeout": 99,
            "effort": effort,
            "persona_file": str(persona),
        }
        assert cli.calls == [expected, expected]

    @pytest.mark.parametrize(
        "error",
        [
            FileNotFoundError("coding-agent persona not found: x"),
            asyncio.TimeoutError(),
        ],
    )
    async def test_exceptions_propagate(self, invoke, sleeps, error):
        cli = FakeCli([error, OK])

        with pytest.raises(type(error)) as raised:
            await invoke(cli)

        assert raised.value is error
        assert len(cli.calls) == 1
        assert sleeps == []
