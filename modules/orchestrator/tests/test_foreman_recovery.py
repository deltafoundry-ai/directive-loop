"""Unit tests for the Foreman build-recovery mechanism (M23).

The Claude CLI (``tools.invoke_claude_cli``) and ``asyncio.sleep`` are always faked.
"""
import logging
from pathlib import Path

import pytest

import app.core.config_loader as config_loader
import app.orchestrator.foreman as foreman
import app.orchestrator.observability as observability
from app.orchestrator.foreman import (
    _CLI_TRANSIENT_API_SIGNATURES,
    _CLI_USAGE_LIMIT_SIGNATURES,
    _CliFailureClass,
    _invoke_with_recovery,
    _parse_usage_reset_seconds,
    classify_cli_failure,
)

# cde-38-14 cycle-5 SD-04 M20, 2026-06-21 — .ai/foreman_session.log Phase-1 stdout
# cde-41-7 M18, 2026-09-06T18:11:42Z — .claude/<thread>.jsonl final assistant message
_OBSERVED_USAGE_LIMIT_MESSAGES = [
    # cde-38-14 cycle-5 SD-04 M20, 2026-06-21 — .ai/foreman_session.log Phase-1 stdout
    "You've hit your session limit · resets 11:20am (America/Merida)",
    # cde-41-7 M18, 2026-09-06T18:11:42Z — .claude/<thread>.jsonl final assistant message
    "You've hit your session limit · resets 2pm (America/Merida)",
]

CAP_60 = config_loader.RecoveryConfig(
    api_retry_max=3, api_retry_base_delay_seconds=10, usage_limit_wait_cap_minutes=60
)


def _recovery(api_retry_max=3, base=10, cap_minutes=60):
    return config_loader.RecoveryConfig(
        api_retry_max=api_retry_max,
        api_retry_base_delay_seconds=base,
        usage_limit_wait_cap_minutes=cap_minutes,
    )


class Harness:
    """Fakes the CLI and asyncio.sleep; records calls, sleeps and an ordered trace."""

    def __init__(self, results):
        self.results = list(results)
        self.calls = []
        self.sleeps = []
        self.trace = []

    async def fake_cli(self, **kwargs):
        self.calls.append(kwargs)
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    async def fake_sleep(self, seconds):
        self.sleeps.append(seconds)
        self.trace.append(f"sleep:{seconds}")


@pytest.fixture
def harness_factory(monkeypatch):
    def make(results):
        h = Harness(results)
        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", h.fake_cli)
        monkeypatch.setattr(foreman.asyncio, "sleep", h.fake_sleep)
        return h

    return make


async def _run(recovery=CAP_60, n=1, phase=1, project_path=Path("/proj")):
    return await _invoke_with_recovery(
        "the prompt",
        project_path=project_path,
        milestone_number=n,
        phase=phase,
        model="m",
        timeout=5,
        recovery=recovery,
        effort="high",
    )


class TestClassification:
    def test_enum_members(self):
        assert {m.value for m in _CliFailureClass} == {"transient_api", "usage_limit", "fatal"}
        assert len(_CliFailureClass) == 3

    def test_signature_arity(self):
        assert len(_CLI_USAGE_LIMIT_SIGNATURES) == 12
        assert len(_CLI_TRANSIENT_API_SIGNATURES) == 14

    def test_rc_zero_is_fatal_before_haystack(self):
        assert classify_cli_failure(0, "usage limit", "overloaded") is _CliFailureClass.FATAL

    def test_connection_reset_is_transient_not_usage(self):
        assert (
            classify_cli_failure(1, "", "connection reset by peer") is _CliFailureClass.TRANSIENT_API
        )

    def test_git_reset_prose_is_fatal(self):
        assert (
            classify_cli_failure(1, "run git reset to undo the commit", "") is _CliFailureClass.FATAL
        )

    def test_transient_signature(self):
        assert classify_cli_failure(1, "", "API Error: 503") is _CliFailureClass.TRANSIENT_API

    def test_500_trailing_space(self):
        assert classify_cli_failure(1, "used 5000 tokens", "") is _CliFailureClass.FATAL
        assert classify_cli_failure(1, "HTTP 500 from upstream", "") is _CliFailureClass.TRANSIENT_API

    def test_case_insensitive(self):
        assert classify_cli_failure(1, "", "Usage Limit Reached") is _CliFailureClass.USAGE_LIMIT
        assert classify_cli_failure(1, "", "API Overloaded") is _CliFailureClass.TRANSIENT_API

    def test_usage_beats_transient(self):
        assert classify_cli_failure(1, "", "overloaded; usage limit") is _CliFailureClass.USAGE_LIMIT

    def test_unrecognized_nonzero_is_fatal(self):
        assert classify_cli_failure(2, "boom", "bad thing") is _CliFailureClass.FATAL

    def test_tail_bound(self):
        assert foreman._CLI_CLASSIFY_STDOUT_TAIL_CHARS == 500
        assert classify_cli_failure(1, "usage limit" + "x" * 600, "") is _CliFailureClass.FATAL
        assert (
            classify_cli_failure(1, "x" * 600 + "usage limit", "") is _CliFailureClass.USAGE_LIMIT
        )
        assert (
            classify_cli_failure(1, "x" * 600, "usage limit") is _CliFailureClass.USAGE_LIMIT
        )

    def test_observed_messages_classify_as_usage_limit(self):
        assert _OBSERVED_USAGE_LIMIT_MESSAGES
        for message in _OBSERVED_USAGE_LIMIT_MESSAGES:
            assert classify_cli_failure(1, message, "") is _CliFailureClass.USAGE_LIMIT

    def test_corpus_shares_no_element_with_signatures(self):
        assert not set(_OBSERVED_USAGE_LIMIT_MESSAGES) & set(_CLI_USAGE_LIMIT_SIGNATURES)


class TestParseResetSeconds:
    def test_constants(self):
        assert len(foreman._UNIT_SECONDS) == 12
        assert foreman._USAGE_WAIT_BUFFER_SECONDS == 15
        assert foreman._USAGE_WAIT_MAX_CYCLES == 2
        assert foreman._CODING_PERSONA_RELPATH == Path(
            "blueprints/personas/CLAUDE_CODING_AGENT.md"
        )
        assert isinstance(foreman._CODING_PERSONA_RELPATH, Path)

    @pytest.mark.parametrize(
        "text",
        ["1094 passed in 2.38s", "===== 1110 passed, 3 warnings in 41.20s ====="],
    )
    def test_pytest_summaries_in_stdout_tail_parse_to_none(self, text):
        assert _parse_usage_reset_seconds("some output\n" + text) is None
        assert _parse_usage_reset_seconds(text, "") is None

    @pytest.mark.parametrize(
        "text,expected",
        [
            ("retry-after: 120", 120),
            ("Retry-After 120", 120),
            ("retry after: 90", 90),
            ("retry-after 45", 45),
            ("retry-after: 5 minutes", 5),
            ("try again in 5 minutes", 300),
            ("resets in 2 h", 7200),
            ("resets in 2 hours", 7200),
            ("Resets in 2 Hours", 7200),
            ("try again in 5 minutes; retry-after: 120", 120),
            ("try again in 5 minutes ", 300),
        ],
    )
    def test_parse_reset_seconds_matches(self, text, expected):
        assert _parse_usage_reset_seconds(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "try again in0s",
            "resets in30 minutes",
            "resets in 1 hour",
            "try again in 5 minutes " + "x" * 600,
        ],
    )
    def test_parse_reset_seconds_none(self, text):
        assert _parse_usage_reset_seconds(text) is None

    def test_stderr_is_parsed_too(self):
        assert _parse_usage_reset_seconds("", "retry-after: 7") == 7

    def test_observed_clock_time_messages_parse_to_none(self):
        for message in _OBSERVED_USAGE_LIMIT_MESSAGES:
            assert _parse_usage_reset_seconds(message) is None


class TestInvokeWithRecovery:
    async def test_success_first_try(self, harness_factory):
        h = harness_factory([(0, "out", "err")])
        assert await _run() == (0, "out", "err", False)
        assert h.sleeps == []
        assert len(h.calls) == 1

    async def test_cli_called_with_keywords_and_persona(self, harness_factory):
        h = harness_factory([(0, "", "")])
        await _run(project_path=Path("/some/proj"))
        assert h.calls == [
            {
                "prompt": "the prompt",
                "project_path": "/some/proj",
                "model": "m",
                "timeout": 5,
                "effort": "high",
                "persona_file": "/some/proj/blueprints/personas/CLAUDE_CODING_AGENT.md",
            }
        ]

    async def test_fatal_no_retry(self, harness_factory):
        h = harness_factory([(2, "boom", "bad")])
        assert await _run() == (2, "boom", "bad", False)
        assert h.sleeps == []
        assert len(h.calls) == 1

    async def test_transient_then_success(self, harness_factory):
        h = harness_factory([(1, "", "API Error: 503"), (0, "ok", "")])
        assert await _run() == (0, "ok", "", False)
        assert h.sleeps == [10]

    async def test_transient_exhausted_backoff(self, harness_factory):
        h = harness_factory([(1, "", "overloaded")] * 4)
        result = await _run()
        assert result == (1, "", "overloaded", False)
        assert h.sleeps == [10, 30, 90]
        assert len(h.calls) == 4

    async def test_transient_warning_text(self, harness_factory, caplog):
        harness_factory([(1, "", "overloaded"), (0, "", "")])
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            await _run(n=4, phase=2)
        assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
            "MILESTONE 4 Phase 2 transient API error (rc=1). Retrying in 10s (attempt 1/3)..."
        ]

    async def test_usage_at_cap_waits(self, harness_factory):
        h = harness_factory(
            [(1, "", "usage limit reached. retry-after: 3600"), (0, "ok", "")]
        )
        assert await _run() == (0, "ok", "", False)
        assert h.sleeps == [3615]
        assert len(h.calls) == 2

    async def test_usage_over_cap_pauses_with_banner(self, harness_factory, caplog):
        h = harness_factory([(1, "", "usage limit reached. retry-after: 3601")])
        with caplog.at_level(logging.ERROR, logger=foreman.logger.name):
            result = await _run(n=7, phase=2)
        assert result == (1, "", "usage limit reached. retry-after: 3601", True)
        assert h.sleeps == []
        assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] == [
            "===== FOREMAN PAUSED (usage limit) — milestone 7 Phase 2 ===== "
            "reset=3601s cap=3600s. Cursor NOT advanced; re-run the Foreman to resume "
            "from milestone 7. ======"
        ]

    async def test_unknown_reset_banner(self, harness_factory, caplog):
        h = harness_factory([(1, _OBSERVED_USAGE_LIMIT_MESSAGES[1], "")])
        with caplog.at_level(logging.ERROR, logger=foreman.logger.name):
            result = await _run()
        assert result[3] is True
        assert h.sleeps == []
        messages = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert len(messages) == 1
        assert "reset=unknown cap=3600s" in messages[0]
        assert "Nones" not in messages[0]

    async def test_no_event_on_pause(self, harness_factory, monkeypatch):
        recorded = []

        async def recorder(*args, **kwargs):
            recorded.append((args, kwargs))

        monkeypatch.setattr(observability, "log_event", recorder)
        harness_factory([(1, "", "usage limit. retry-after: 99999")])
        result = await _run()
        assert result[3] is True
        assert recorded == []

    async def test_three_usage_limits_pause_after_two_sleeps(self, harness_factory, caplog):
        h = harness_factory([(1, "", "usage limit. retry-after: 5")] * 3)
        with caplog.at_level(logging.ERROR, logger=foreman.logger.name):
            result = await _run(n=3, phase=1)
        assert result[3] is True
        assert h.sleeps == [20, 20]
        assert len(h.calls) == 3
        assert any("FOREMAN PAUSED (usage limit)" in r.getMessage() for r in caplog.records)

    async def test_waitable_usage_limit_logs_before_sleep_then_retries(
        self, harness_factory, monkeypatch
    ):
        h = harness_factory([(1, "", "usage limit. retry-after: 30"), (0, "ok", "")])

        class Handler(logging.Handler):
            def emit(self, record):
                h.trace.append(f"log:{record.levelno}:{record.getMessage()}")

        handler = Handler()
        foreman.logger.addHandler(handler)
        old_level = foreman.logger.level
        foreman.logger.setLevel(logging.DEBUG)
        try:
            result = await _run(n=5, phase=2)
        finally:
            foreman.logger.removeHandler(handler)
            foreman.logger.setLevel(old_level)
        assert result == (0, "ok", "", False)
        assert h.trace == [
            f"log:{logging.WARNING}:MILESTONE 5 Phase 2 usage limit detected. "
            "Waiting 45s (cycle 1/2)...",
            "sleep:45",
        ]

    async def test_file_not_found_propagates(self, harness_factory):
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

    async def test_independent_budgets_transient_usage_transient(self, harness_factory):
        usage = (1, "", "usage limit. retry-after: 5")
        trans = (1, "", "overloaded")
        h = harness_factory([trans, usage, trans])
        result = await _run(recovery=_recovery(api_retry_max=1))
        assert result == (1, "", "overloaded", False)
        assert len(h.calls) == 3
        assert h.sleeps == [10, 20]

    async def test_independent_budgets_usage_transient_usage_transient(self, harness_factory):
        usage = (1, "", "usage limit. retry-after: 5")
        trans = (1, "", "overloaded")
        h = harness_factory([usage, trans, usage, trans])
        result = await _run(recovery=_recovery(api_retry_max=1))
        assert result == (1, "", "overloaded", False)
        assert len(h.calls) == 4
        assert h.sleeps == [20, 10, 20]

    async def test_independent_budgets_third_usage_pauses(self, harness_factory):
        usage = (1, "", "usage limit. retry-after: 5")
        trans = (1, "", "overloaded")
        h = harness_factory([usage, trans, usage, trans, usage])
        result = await _run(recovery=_recovery(api_retry_max=3))
        assert result[3] is True
        assert len(h.calls) == 5
        assert h.sleeps == [20, 10, 20, 30]
