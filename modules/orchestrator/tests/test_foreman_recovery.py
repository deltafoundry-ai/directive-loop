"""Unit tests for the Foreman build-recovery helpers (M23).

``tools.invoke_claude_cli`` and ``asyncio.sleep`` are always faked; nothing here starts a
real CLI process or waits.
"""

import logging
from pathlib import Path

import pytest

import app.core.config_loader as config_loader
import app.orchestrator.observability as observability
from app.orchestrator import foreman
from app.orchestrator.foreman import (
    _CLI_CLASSIFY_STDOUT_TAIL_CHARS,
    _CLI_TRANSIENT_API_SIGNATURES,
    _CLI_USAGE_LIMIT_SIGNATURES,
    _USAGE_WAIT_MAX_CYCLES,
    _CliFailureClass,
    _invoke_with_recovery,
    _parse_usage_reset_seconds,
    classify_cli_failure,
)

# Verbatim observed CLI messages. Each entry carries build, date and source-file provenance.
_OBSERVED_USAGE_LIMIT_MESSAGES = [
    # cde-38-14 cycle-5 SD-04 M20, 2026-06-21 — .ai/foreman_session.log Phase-1 stdout
    "You've hit your session limit · resets 11:20am (America/Merida)",
    # cde-41-7 M18, 2026-09-06T18:11:42Z — .claude/<thread>.jsonl final assistant message
    "You've hit your session limit · resets 2pm (America/Merida)",
]


# --------------------------------------------------------------------------- classifier


class TestClassification:
    def test_signature_arity(self):
        assert len(_CLI_USAGE_LIMIT_SIGNATURES) == 12
        assert len(_CLI_TRANSIENT_API_SIGNATURES) == 14
        assert "session limit" in _CLI_USAGE_LIMIT_SIGNATURES
        assert "500 " in _CLI_TRANSIENT_API_SIGNATURES

    def test_tail_chars_constant(self):
        assert _CLI_CLASSIFY_STDOUT_TAIL_CHARS == 500

    def test_enum_values(self):
        assert issubclass(_CliFailureClass, str)
        assert _CliFailureClass.TRANSIENT_API.value == "transient_api"
        assert _CliFailureClass.USAGE_LIMIT.value == "usage_limit"
        assert _CliFailureClass.FATAL.value == "fatal"
        assert len(_CliFailureClass) == 3

    def test_returncode_zero_is_fatal_before_haystack(self):
        assert classify_cli_failure(0, "usage limit", "overloaded") is _CliFailureClass.FATAL

    def test_case_insensitive(self):
        assert classify_cli_failure(1, "", "Usage Limit Reached") is _CliFailureClass.USAGE_LIMIT
        assert classify_cli_failure(1, "", "API Overloaded") is _CliFailureClass.TRANSIENT_API

    def test_trailing_space_of_500_signature(self):
        assert classify_cli_failure(1, "used 5000 tokens", "") is _CliFailureClass.FATAL
        assert classify_cli_failure(1, "HTTP 500 from upstream", "") is _CliFailureClass.TRANSIENT_API

    def test_connection_reset_is_transient_not_usage(self):
        assert classify_cli_failure(1, "connection reset by peer", "") is _CliFailureClass.TRANSIENT_API

    def test_transient_signature(self):
        assert classify_cli_failure(1, "API Error: 503", "") is _CliFailureClass.TRANSIENT_API

    def test_git_reset_prose_is_fatal(self):
        assert classify_cli_failure(1, "I ran git reset --hard", "") is _CliFailureClass.FATAL

    def test_tail_bounding(self):
        assert classify_cli_failure(1, "usage limit" + "x" * 600, "") is _CliFailureClass.FATAL
        assert classify_cli_failure(1, "x" * 600 + "usage limit", "") is _CliFailureClass.USAGE_LIMIT
        assert classify_cli_failure(1, "x" * 600, "usage limit") is _CliFailureClass.USAGE_LIMIT

    def test_usage_beats_transient(self):
        assert classify_cli_failure(1, "overloaded", "usage limit") is _CliFailureClass.USAGE_LIMIT
        assert classify_cli_failure(1, "rate limit; 503", "") is _CliFailureClass.USAGE_LIMIT

    def test_unrecognized_nonzero_is_fatal(self):
        assert classify_cli_failure(2, "boom", "bad things") is _CliFailureClass.FATAL

    def test_observed_messages_classify_as_usage_limit(self):
        for message in _OBSERVED_USAGE_LIMIT_MESSAGES:
            assert classify_cli_failure(1, message, "") is _CliFailureClass.USAGE_LIMIT

    def test_observed_corpus_shares_no_element_with_signatures(self):
        assert not set(_OBSERVED_USAGE_LIMIT_MESSAGES) & set(_CLI_USAGE_LIMIT_SIGNATURES)


# --------------------------------------------------------------------------- reset parsing


class TestParseUsageResetSeconds:
    def test_pytest_summaries_in_stdout_tail_parse_to_none(self):
        assert _parse_usage_reset_seconds("some output\n1094 passed in 2.38s") is None
        assert _parse_usage_reset_seconds("===== 1110 passed, 3 warnings in 41.20s =====") is None

    @pytest.mark.parametrize("text", ["try again in0s", "resets in30 minutes"])
    def test_parse_reset_seconds_none(self, text):
        assert _parse_usage_reset_seconds(text) is None

    def test_singular_unit_is_none(self):
        assert _parse_usage_reset_seconds("resets in 1 hour") is None

    @pytest.mark.parametrize(
        "text, expected",
        [
            ("resets in 2 h", 7200),
            ("resets in 2 hours", 7200),
            ("Resets in 2 Hours", 7200),
            ("retry-after: 120", 120),
            ("Retry-After 120", 120),
            ("retry-after 45", 45),
            ("retry after: 90", 90),
            ("retry-after: 5 minutes", 5),
            ("try again in 5 minutes", 300),
        ],
    )
    def test_parse_reset_seconds_matches(self, text, expected):
        assert _parse_usage_reset_seconds(text) == expected

    def test_observed_clock_time_messages_parse_to_none(self):
        for message in _OBSERVED_USAGE_LIMIT_MESSAGES:
            assert _parse_usage_reset_seconds(message) is None

    def test_tail_bounding(self):
        assert _parse_usage_reset_seconds("try again in 5 minutes ") == 300
        assert _parse_usage_reset_seconds("try again in 5 minutes " + "x" * 600) is None

    def test_stderr_is_parsed_and_defaults_empty(self):
        assert _parse_usage_reset_seconds("", "retry-after: 7") == 7
        assert _parse_usage_reset_seconds("retry-after: 7") == 7

    def test_precedence_order(self):
        assert _parse_usage_reset_seconds("try again in 5 minutes; retry-after: 120") == 120


# --------------------------------------------------------------------------- invocation


RECOVERY = config_loader.RecoveryConfig(
    api_retry_max=3,
    api_retry_base_delay_seconds=10,
    usage_limit_wait_cap_minutes=60,
)


class Harness:
    """Records an ordered stream of CLI calls, log records and sleeps."""

    def __init__(self, results):
        self.results = list(results)
        self.calls: list[dict] = []
        self.sleeps: list[float] = []
        self.events: list[str] = []
        self.records: list[logging.LogRecord] = []

    async def fake_cli(self, **kwargs):
        self.calls.append(kwargs)
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    async def fake_sleep(self, delay):
        self.sleeps.append(delay)
        self.events.append(f"sleep:{delay}")

    def messages(self, level=None):
        return [r.getMessage() for r in self.records if level is None or r.levelno == level]


@pytest.fixture
def harness_factory(monkeypatch):
    handlers = []

    def make(results):
        h = Harness(results)

        class _Handler(logging.Handler):
            def emit(self, record):
                h.records.append(record)
                if record.levelno == logging.WARNING:
                    h.events.append("log")

        handler = _Handler(level=logging.DEBUG)
        foreman.logger.addHandler(handler)
        handlers.append(handler)
        monkeypatch.setattr(foreman.logger, "level", logging.DEBUG)
        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", h.fake_cli)
        monkeypatch.setattr(foreman.asyncio, "sleep", h.fake_sleep)
        return h

    yield make
    for handler in handlers:
        foreman.logger.removeHandler(handler)


async def _run(recovery=RECOVERY, **overrides):
    kwargs = dict(
        project_path=Path("/proj"),
        milestone_number=7,
        phase=1,
        model="m",
        timeout=99,
        recovery=recovery,
        effort="high",
    )
    kwargs.update(overrides)
    return await _invoke_with_recovery("the prompt", **kwargs)


class TestInvokeWithRecovery:
    async def test_first_try_success(self, harness_factory):
        h = harness_factory([(0, "out", "err")])
        assert await _run() == (0, "out", "err", False)
        assert h.sleeps == []
        assert len(h.calls) == 1

    async def test_keyword_invocation_and_persona_path(self, harness_factory):
        h = harness_factory([(0, "", "")])
        await _run()
        assert h.calls == [
            {
                "prompt": "the prompt",
                "project_path": "/proj",
                "model": "m",
                "timeout": 99,
                "effort": "high",
                "persona_file": str(Path("/proj") / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md"),
            }
        ]
        assert isinstance(foreman._CODING_PERSONA_RELPATH, Path)
        assert foreman._CODING_PERSONA_RELPATH == Path("blueprints/personas/CLAUDE_CODING_AGENT.md")

    async def test_persona_passed_on_every_call(self, harness_factory):
        h = harness_factory([(1, "", "overloaded"), (0, "", "")])
        await _run()
        assert len(h.calls) == 2
        assert all(c["persona_file"].endswith("CLAUDE_CODING_AGENT.md") for c in h.calls)

    async def test_fatal_no_retry(self, harness_factory):
        h = harness_factory([(2, "boom", "bad")])
        assert await _run() == (2, "boom", "bad", False)
        assert h.sleeps == []
        assert len(h.calls) == 1

    async def test_transient_exhausted_backoff(self, harness_factory):
        h = harness_factory([(1, "", "overloaded")] * 4)
        result = await _run()
        assert result == (1, "", "overloaded", False)
        assert h.sleeps == [10, 30, 90]
        assert len(h.calls) == 4
        warnings = h.messages(logging.WARNING)
        assert warnings[0] == (
            "MILESTONE 7 Phase 1 transient API error (rc=1). Retrying in 10s (attempt 1/3)..."
        )

    async def test_transient_then_success(self, harness_factory):
        h = harness_factory([(1, "", "503"), (0, "ok", "")])
        assert await _run() == (0, "ok", "", False)
        assert h.sleeps == [10]

    async def test_missing_persona_propagates(self, harness_factory):
        h = harness_factory([FileNotFoundError("coding-agent persona not found: x")])
        with pytest.raises(FileNotFoundError):
            await _run()
        assert len(h.calls) == 1
        assert h.sleeps == []

    async def test_timeout_propagates(self, harness_factory):
        import asyncio

        h = harness_factory([asyncio.TimeoutError()])
        with pytest.raises(asyncio.TimeoutError):
            await _run()
        assert h.sleeps == []

    async def test_waitable_usage_limit_logs_before_sleep_then_retries(self, harness_factory):
        h = harness_factory([(1, "", "usage limit. retry-after: 30"), (0, "ok", "")])
        assert await _run() == (0, "ok", "", False)
        assert h.events == ["log", "sleep:45"]
        assert h.messages(logging.WARNING) == [
            "MILESTONE 7 Phase 1 usage limit detected. Waiting 45s (cycle 1/2)..."
        ]

    async def test_reset_at_cap_waits(self, harness_factory):
        h = harness_factory([(1, "", "usage limit reached. retry-after: 3600"), (0, "ok", "")])
        assert await _run() == (0, "ok", "", False)
        assert h.sleeps == [3615]
        assert len(h.calls) == 2

    async def test_reset_over_cap_pauses(self, harness_factory):
        h = harness_factory([(1, "", "usage limit reached. retry-after: 3601")])
        result = await _run()
        assert result == (1, "", "usage limit reached. retry-after: 3601", True)
        assert h.sleeps == []
        errors = h.messages(logging.ERROR)
        assert len(errors) == 1
        assert "reset=3601s cap=3600s" in errors[0]
        assert errors[0].startswith("===== FOREMAN PAUSED (usage limit) — milestone 7 Phase 1 =====")
        assert "re-run the Foreman to resume from milestone 7" in errors[0]

    async def test_cycles_bound(self, harness_factory):
        h = harness_factory([(1, "", "usage limit. retry-after: 5")] * 3)
        assert _USAGE_WAIT_MAX_CYCLES == 2
        result = await _run()
        assert result[3] is True
        assert h.sleeps == [20, 20]
        assert len(h.calls) == 3
        errors = h.messages(logging.ERROR)
        assert len(errors) == 1
        assert "FOREMAN PAUSED (usage limit)" in errors[0]

    async def test_unparseable_reset_banner_says_unknown(self, harness_factory):
        h = harness_factory([(1, _OBSERVED_USAGE_LIMIT_MESSAGES[1], "")])
        result = await _run()
        assert result[3] is True
        assert h.sleeps == []
        (banner,) = h.messages(logging.ERROR)
        assert "reset=unknown cap=3600s" in banner
        assert "reset=None" not in banner

    async def test_pause_emits_no_observability_event(self, harness_factory, monkeypatch):
        calls = []

        async def recorder(*args, **kwargs):
            calls.append((args, kwargs))

        monkeypatch.setattr(observability, "log_event", recorder)
        harness_factory([(1, "", "usage limit. retry-after: 3601")])
        result = await _run()
        assert result[3] is True
        assert calls == []

    async def test_independent_budgets_transient_usage_transient(self, harness_factory):
        recovery = RECOVERY._replace(api_retry_max=1)
        h = harness_factory(
            [
                (1, "", "overloaded"),
                (1, "", "usage limit. retry-after: 5"),
                (1, "", "overloaded"),
            ]
        )
        result = await _run(recovery=recovery)
        assert result == (1, "", "overloaded", False)
        assert len(h.calls) == 3
        assert h.sleeps == [10, 20]

    async def test_independent_budgets_usage_transient_usage_transient(self, harness_factory):
        recovery = RECOVERY._replace(api_retry_max=1)
        h = harness_factory(
            [
                (1, "", "usage limit. retry-after: 5"),
                (1, "", "overloaded"),
                (1, "", "usage limit. retry-after: 5"),
                (1, "", "overloaded"),
            ]
        )
        result = await _run(recovery=recovery)
        assert result == (1, "", "overloaded", False)
        assert len(h.calls) == 4
        assert h.sleeps == [20, 10, 20]
