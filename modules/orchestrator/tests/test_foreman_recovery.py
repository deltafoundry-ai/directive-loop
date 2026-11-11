"""Unit tests for the Foreman build-recovery helpers (classifier, reset parser, retry/pause wrapper)."""

import logging
from collections import namedtuple
from pathlib import Path

import pytest

import app.core.tools as tools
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

_OBSERVED_USAGE_LIMIT_MESSAGES = [
    # cde-38-14 cycle-5 SD-04 M20, 2026-06-21 — .ai/foreman_session.log Phase-1 stdout
    "You've hit your session limit · resets 11:20am (America/Merida)",
    # cde-41-7 M18, 2026-09-06T18:11:42Z — .claude/<thread>.jsonl final assistant message
    "You've hit your session limit · resets 2pm (America/Merida)",
]

Recovery = namedtuple(
    "Recovery",
    ["api_retry_max", "api_retry_base_delay_seconds", "usage_limit_wait_cap_minutes"],
)


def _recovery(api_retry_max=3, base=10, cap_minutes=60):
    return Recovery(api_retry_max, base, cap_minutes)


class TestClassification:
    def test_signature_arity(self):
        assert len(_CLI_USAGE_LIMIT_SIGNATURES) == 12
        assert len(_CLI_TRANSIENT_API_SIGNATURES) == 14

    def test_observed_messages_classify_as_usage_limit(self):
        for message in _OBSERVED_USAGE_LIMIT_MESSAGES:
            assert classify_cli_failure(1, message, "") == _CliFailureClass.USAGE_LIMIT
            assert classify_cli_failure(1, "", message) == _CliFailureClass.USAGE_LIMIT

    def test_observed_corpus_disjoint_from_signatures(self):
        assert set(_OBSERVED_USAGE_LIMIT_MESSAGES).isdisjoint(_CLI_USAGE_LIMIT_SIGNATURES)

    def test_enum_values_are_lowercase_str(self):
        assert _CliFailureClass.TRANSIENT_API == "transient_api"
        assert _CliFailureClass.USAGE_LIMIT == "usage_limit"
        assert _CliFailureClass.FATAL == "fatal"
        assert isinstance(_CliFailureClass.FATAL, str)

    @pytest.mark.parametrize("text", ["connection reset", "connection reset by peer"])
    def test_connection_reset_is_transient_not_usage(self, text):
        assert classify_cli_failure(1, "", text) == _CliFailureClass.TRANSIENT_API
        assert classify_cli_failure(1, text, "") == _CliFailureClass.TRANSIENT_API

    @pytest.mark.parametrize("text", ["API Error: 503", "HTTP 500 from upstream"])
    def test_transient_signature(self, text):
        assert classify_cli_failure(1, "", text) == _CliFailureClass.TRANSIENT_API

    @pytest.mark.parametrize("text", ["git reset", "I ran git reset --hard"])
    def test_git_reset_prose_is_fatal(self, text):
        assert classify_cli_failure(1, text, "") == _CliFailureClass.FATAL

    def test_used_5000_tokens_is_fatal(self):
        assert classify_cli_failure(1, "used 5000 tokens", "") == _CliFailureClass.FATAL

    def test_returncode_zero_is_fatal(self):
        assert (
            classify_cli_failure(0, "usage limit", "overloaded") == _CliFailureClass.FATAL
        )

    def test_case_insensitivity(self):
        assert (
            classify_cli_failure(1, "", "Usage Limit Reached") == _CliFailureClass.USAGE_LIMIT
        )
        assert (
            classify_cli_failure(1, "", "API Overloaded") == _CliFailureClass.TRANSIENT_API
        )

    def test_tail_bounding_value(self):
        assert foreman._CLI_CLASSIFY_STDOUT_TAIL_CHARS == 500

    def test_tail_bounding_property(self):
        assert (
            classify_cli_failure(1, "usage limit" + "x" * 600, "") == _CliFailureClass.FATAL
        )
        assert (
            classify_cli_failure(1, "x" * 600 + "usage limit", "")
            == _CliFailureClass.USAGE_LIMIT
        )
        assert (
            classify_cli_failure(1, "x" * 600, "usage limit") == _CliFailureClass.USAGE_LIMIT
        )

    def test_usage_beats_transient(self):
        assert (
            classify_cli_failure(1, "", "usage limit; API Error: 503")
            == _CliFailureClass.USAGE_LIMIT
        )

    def test_unrecognized_nonzero_is_fatal(self):
        assert classify_cli_failure(2, "boom", "bad") == _CliFailureClass.FATAL


class TestParseResetSeconds:
    @pytest.mark.parametrize(
        "stdout",
        ["1094 passed in 2.38s", "===== 1110 passed, 3 warnings in 41.20s ====="],
    )
    def test_pytest_summaries_in_stdout_tail_parse_to_none(self, stdout):
        assert _parse_usage_reset_seconds("some output\n" + stdout, "") is None
        assert _parse_usage_reset_seconds(stdout) is None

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
        ],
    )
    def test_parse_reset_seconds_matches(self, text, expected):
        assert _parse_usage_reset_seconds(text, "") == expected

    @pytest.mark.parametrize(
        "text",
        ["try again in0s", "resets in30 minutes", "resets in 1 hour"],
    )
    def test_parse_reset_seconds_none(self, text):
        assert _parse_usage_reset_seconds(text, "") is None

    def test_observed_clock_time_messages_parse_to_none(self):
        for message in _OBSERVED_USAGE_LIMIT_MESSAGES:
            assert _parse_usage_reset_seconds(message, "") is None

    def test_stderr_is_read(self):
        assert _parse_usage_reset_seconds("", "retry-after: 7") == 7

    def test_tail_bounding(self):
        assert _parse_usage_reset_seconds("try again in 5 minutes ", "") == 300
        assert _parse_usage_reset_seconds("try again in 5 minutes " + "x" * 600, "") is None

    def test_precedence_tuple_order(self):
        assert _parse_usage_reset_seconds("try again in 5 minutes; retry-after: 120", "") == 120


class _Harness:
    """Scripted CLI results, with one ordered record of sleeps and log lines."""

    def __init__(self, monkeypatch, results):
        self.results = list(results)
        self.calls = []
        self.sleeps = []
        self.events = []
        self.records = []

        async def fake_cli(*args, **kwargs):
            self.calls.append((args, kwargs))
            item = self.results.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        async def fake_sleep(seconds):
            self.sleeps.append(seconds)
            self.events.append(f"sleep:{seconds}")

        monkeypatch.setattr(tools, "invoke_claude_cli", fake_cli)
        monkeypatch.setattr(foreman.asyncio, "sleep", fake_sleep)

        harness = self

        class _Handler(logging.Handler):
            def emit(self, record):
                harness.records.append(record)
                harness.events.append(f"log:{record.levelname}:{record.getMessage()}")

        self.handler = _Handler(level=logging.DEBUG)
        foreman.logger.addHandler(self.handler)
        self._old_level = foreman.logger.level
        foreman.logger.setLevel(logging.DEBUG)

    def close(self):
        foreman.logger.removeHandler(self.handler)
        foreman.logger.setLevel(self._old_level)

    async def run(self, recovery=None, **overrides):
        kwargs = dict(
            project_path=Path("/proj"),
            milestone_number=1,
            phase=1,
            model="m",
            timeout=5,
            recovery=recovery or _recovery(),
        )
        kwargs.update(overrides)
        return await _invoke_with_recovery("prompt", **kwargs)

    def errors(self):
        return [r.getMessage() for r in self.records if r.levelno == logging.ERROR]


@pytest.fixture
def harness_factory(monkeypatch):
    made = []

    def make(results):
        h = _Harness(monkeypatch, results)
        made.append(h)
        return h

    yield make
    for h in made:
        h.close()


class TestInvokeWithRecovery:
    async def test_success_first_try(self, harness_factory):
        h = harness_factory([(0, "out", "err")])
        assert await h.run() == (0, "out", "err", False)
        assert h.sleeps == []
        assert len(h.calls) == 1

    async def test_cli_call_shape(self, harness_factory):
        h = harness_factory([(0, "o", "")])
        await h.run(effort="high")
        args, kwargs = h.calls[0]
        assert args == ("prompt",)
        assert kwargs["project_path"] == "/proj"
        assert kwargs["model"] == "m"
        assert kwargs["timeout"] == 5
        assert kwargs["effort"] == "high"
        assert kwargs["persona_file"] == str(
            Path("/proj") / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md"
        )
        assert isinstance(foreman._CODING_PERSONA_RELPATH, Path)

    async def test_fatal_no_retry(self, harness_factory):
        h = harness_factory([(2, "", "something broke")])
        assert await h.run() == (2, "", "something broke", False)
        assert h.sleeps == []
        assert len(h.calls) == 1

    async def test_transient_then_success(self, harness_factory):
        h = harness_factory([(1, "", "API Error: 503"), (0, "ok", "")])
        assert await h.run() == (0, "ok", "", False)
        assert h.sleeps == [10]
        assert len(h.calls) == 2
        assert any(
            e == "log:WARNING:MILESTONE 1 Phase 1 transient API error (rc=1). Retrying in 10s (attempt 1/3)..."
            for e in h.events
        )

    async def test_transient_exhaustion(self, harness_factory):
        h = harness_factory([(1, "", "overloaded")] * 4)
        rc, _, _, paused = await h.run()
        assert rc != 0
        assert paused is False
        assert h.sleeps == [10, 30, 90]
        assert len(h.calls) == 4

    async def test_waitable_usage_limit_logs_before_sleep_then_retries(self, harness_factory):
        h = harness_factory([(1, "", "usage limit. retry-after: 30"), (0, "ok", "")])
        assert await h.run() == (0, "ok", "", False)
        assert h.sleeps == [45]
        assert h.events == [
            "log:WARNING:MILESTONE 1 Phase 1 usage limit detected. Waiting 45s (cycle 1/2)...",
            "sleep:45",
        ]

    async def test_usage_limit_cycles_bound(self, harness_factory):
        h = harness_factory([(1, "", "usage limit. retry-after: 5")] * 3)
        rc, _, _, paused = await h.run()
        assert rc == 1
        assert paused is True
        assert h.sleeps == [20, 20]
        assert len(h.calls) == 3
        assert len(h.errors()) == 1
        assert "FOREMAN PAUSED (usage limit)" in h.errors()[0]

    async def test_waitability_boundary(self, harness_factory):
        h = harness_factory([(1, "", "usage limit reached. retry-after: 3600"), (0, "ok", "")])
        assert await h.run() == (0, "ok", "", False)
        assert h.sleeps == [3615]
        assert len(h.calls) == 2

        h2 = harness_factory([(1, "", "usage limit reached. retry-after: 3601")])
        _, _, _, paused = await h2.run()
        assert paused is True
        assert h2.sleeps == []
        assert "reset=3601s cap=3600s" in h2.errors()[0]

    async def test_banner_exact_text(self, harness_factory):
        h = harness_factory([(1, "", "usage limit reached. retry-after: 3601")])
        await h.run(milestone_number=7, phase=2)
        assert h.errors() == [
            "===== FOREMAN PAUSED (usage limit) — milestone 7 Phase 2 ===== reset=3601s cap=3600s. Cursor NOT advanced; re-run the Foreman to resume from milestone 7. ======"
        ]

    async def test_unknown_reset_pause_banner(self, harness_factory):
        h = harness_factory([(1, "", _OBSERVED_USAGE_LIMIT_MESSAGES[1])])
        rc, _, _, paused = await h.run()
        assert paused is True
        assert h.sleeps == []
        banner = h.errors()[0]
        assert "reset=unknown" in banner
        assert "reset=None" not in banner
        assert "reset=Nones" not in banner

    async def test_pause_emits_no_observability_event(self, harness_factory, monkeypatch):
        recorded = []

        async def recorder(*args, **kwargs):
            recorded.append((args, kwargs))

        monkeypatch.setattr(observability, "log_event", recorder)
        h = harness_factory([(1, "", "usage limit reached. retry-after: 3601")])
        _, _, _, paused = await h.run()
        assert paused is True
        assert recorded == []

    async def test_independent_budgets(self, harness_factory):
        transient = (1, "", "API Error: 503")
        usage = (1, "", "usage limit. retry-after: 5")
        rec = _recovery(api_retry_max=1)

        h = harness_factory([transient, usage, transient])
        _, _, _, paused = await h.run(recovery=rec)
        assert len(h.calls) == 3
        assert h.sleeps == [10, 20]
        assert paused is False

        h2 = harness_factory([usage, transient, usage, transient])
        _, _, _, paused2 = await h2.run(recovery=rec)
        assert len(h2.calls) == 4
        assert h2.sleeps == [20, 10, 20]
        assert paused2 is False

    async def test_missing_persona_file_not_found_propagates(self, harness_factory):
        h = harness_factory([FileNotFoundError("coding-agent persona not found: /x")])
        with pytest.raises(FileNotFoundError):
            await h.run()
        assert len(h.calls) == 1
        assert h.sleeps == []
