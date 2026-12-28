"""Unit tests for the Foreman build-recovery helpers (M23): classifier, reset parser, retry/pause wrapper."""
import logging
from pathlib import Path

import pytest

import app.core.config_loader as config_loader
import app.orchestrator.foreman as foreman
import app.orchestrator.observability as observability
from app.orchestrator.foreman import (
    _CLI_CLASSIFY_STDOUT_TAIL_CHARS,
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

USAGE = _CliFailureClass.USAGE_LIMIT
TRANSIENT = _CliFailureClass.TRANSIENT_API
FATAL = _CliFailureClass.FATAL


def test_observed_messages_classify_as_usage_limit():
    for message in _OBSERVED_USAGE_LIMIT_MESSAGES:
        assert classify_cli_failure(1, message, "") == USAGE
        assert classify_cli_failure(1, "", message) == USAGE
    assert not set(_OBSERVED_USAGE_LIMIT_MESSAGES) & set(_CLI_USAGE_LIMIT_SIGNATURES)


def test_enum_values_are_lowercase_strings():
    assert _CliFailureClass.TRANSIENT_API.value == "transient_api"
    assert _CliFailureClass.USAGE_LIMIT.value == "usage_limit"
    assert _CliFailureClass.FATAL.value == "fatal"
    assert _CliFailureClass.FATAL == "fatal"


def test_persona_relpath_is_a_path():
    assert isinstance(foreman._CODING_PERSONA_RELPATH, Path)
    assert foreman._CODING_PERSONA_RELPATH == Path("blueprints/personas/CLAUDE_CODING_AGENT.md")


class TestClassification:
    def test_signature_arity(self):
        assert len(_CLI_USAGE_LIMIT_SIGNATURES) == 12
        assert len(_CLI_TRANSIENT_API_SIGNATURES) == 14

    def test_constants_by_value(self):
        assert _CLI_CLASSIFY_STDOUT_TAIL_CHARS == 500
        assert foreman._USAGE_WAIT_BUFFER_SECONDS == 15
        assert foreman._USAGE_WAIT_MAX_CYCLES == 2

    def test_rc_zero_is_fatal(self):
        assert classify_cli_failure(0, "usage limit", "overloaded") == FATAL

    def test_case_insensitivity(self):
        assert classify_cli_failure(1, "", "Usage Limit Reached") == USAGE
        assert classify_cli_failure(1, "", "API Overloaded") == TRANSIENT

    def test_connection_reset_is_transient_not_usage(self):
        assert classify_cli_failure(1, "", "connection reset by peer") == TRANSIENT

    def test_git_reset_prose_is_fatal(self):
        assert classify_cli_failure(1, "", "git reset --hard") == FATAL

    def test_transient_signature(self):
        assert classify_cli_failure(1, "", "API Error: 503") == TRANSIENT

    def test_usage_beats_transient(self):
        assert classify_cli_failure(1, "", "usage limit hit; upstream 503") == USAGE

    def test_unrecognized_is_fatal(self):
        assert classify_cli_failure(1, "", "syntax error") == FATAL

    def test_stdout_tail_bounding(self):
        assert classify_cli_failure(1, "usage limit" + "x" * 600, "") == FATAL
        assert classify_cli_failure(1, "x" * 600 + "usage limit", "") == USAGE
        assert classify_cli_failure(1, "", "usage limit" + "x" * 600) == USAGE

    @pytest.mark.parametrize(
        "text",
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
            "0.503s",
            "ratio 0.503",
            "1429 tokens",
            "4290 tokens",
            "503.5 MB",
            "a4290fe",
            "used 5000 tokens",
            "\N{LATIN SMALL LETTER E WITH ACUTE}429",
            "429\N{LATIN SMALL LETTER E WITH ACUTE}",
        ],
    )
    def test_numeric_noise_is_fatal(self, text):
        assert classify_cli_failure(1, text, "") == FATAL

    @pytest.mark.parametrize(
        "text",
        [
            "HTTP 429",
            "HTTP 429.",
            '{"status":429}',
            "HTTP 429\nfailed to respond",
            "1429 passed, then HTTP 429",
            "x.py:429: raised on HTTP 429",
            "done.\n429",
            "see foo.py:\n429",
        ],
    )
    def test_numeric_status_is_usage_limit(self, text):
        assert classify_cli_failure(1, text, "") == USAGE

    def test_stdout_start_is_not_preceded_by_stderr_line(self):
        assert classify_cli_failure(1, "429", "some warning") == USAGE

    @pytest.mark.parametrize(
        "text",
        [
            "API Error: 503",
            "upstream (503)",
            "HTTP 500 from upstream",
            "x.py:429: raised on HTTP 502",
            "done\n503 upstream",
            "on line \n503 y",
        ],
    )
    def test_numeric_status_is_transient(self, text):
        assert classify_cli_failure(1, text, "") == TRANSIENT


class TestParseUsageResetSeconds:
    @pytest.mark.parametrize(
        "unit,multiplier",
        [
            ("s", 1), ("sec", 1), ("secs", 1), ("seconds", 1),
            ("m", 60), ("min", 60), ("mins", 60), ("minutes", 60),
            ("h", 3600), ("hr", 3600), ("hrs", 3600), ("hours", 3600),
        ],
    )
    def test_units(self, unit, multiplier):
        assert _parse_usage_reset_seconds(f"try again in 2 {unit}") == 2 * multiplier

    def test_unit_table_has_twelve_keys(self):
        assert len(foreman._UNIT_SECONDS) == 12

    def test_no_singular_unit(self):
        assert _parse_usage_reset_seconds("resets in 1 hour") is None

    def test_case_insensitive(self):
        assert _parse_usage_reset_seconds("Resets in 2 Hours") == 7200
        assert _parse_usage_reset_seconds("resets in 2 h") == 7200
        assert _parse_usage_reset_seconds("resets in 2 hours") == 7200

    def test_spacing_rules(self):
        assert _parse_usage_reset_seconds("try again in0s") is None
        assert _parse_usage_reset_seconds("resets in30 minutes") is None

    @pytest.mark.parametrize(
        "text,expected",
        [
            ("retry-after: 120", 120),
            ("Retry-After 120", 120),
            ("retry after: 90", 90),
            ("retry-after 45", 45),
        ],
    )
    def test_retry_after_variations(self, text, expected):
        assert _parse_usage_reset_seconds(text) == expected

    def test_retry_after_is_seconds_only(self):
        assert _parse_usage_reset_seconds("retry-after: 5 minutes") == 5

    def test_retry_after_wins_over_relative_form(self):
        assert _parse_usage_reset_seconds("try again in 5 minutes; retry-after: 120") == 120

    def test_pytest_summaries_are_none(self):
        assert _parse_usage_reset_seconds("1094 passed in 2.38s") is None
        assert _parse_usage_reset_seconds("===== 1110 passed, 3 warnings in 41.20s =====") is None

    def test_tail_bounding(self):
        assert _parse_usage_reset_seconds("try again in 5 minutes ") == 300
        assert _parse_usage_reset_seconds("try again in 5 minutes " + "x" * 600) is None

    def test_clock_time_is_none(self):
        assert _parse_usage_reset_seconds("You've hit your session limit · resets 2pm (America/Merida)") is None
        for message in _OBSERVED_USAGE_LIMIT_MESSAGES:
            assert _parse_usage_reset_seconds(message) is None

    def test_stderr_defaults_to_empty_and_is_read(self):
        assert _parse_usage_reset_seconds("", "retry-after: 7") == 7


class _Harness:
    """Fakes `tools.invoke_claude_cli` and `asyncio.sleep`, and records an ordered event list."""

    def __init__(self, monkeypatch, results):
        self.results = list(results)
        self.calls = []
        self.sleeps = []
        self.events = []
        self.warnings = []
        self.errors = []
        harness = self

        class _Handler(logging.Handler):
            def emit(self, record):
                message = record.getMessage()
                harness.events.append(f"log:{record.levelname}")
                if record.levelno == logging.WARNING:
                    harness.warnings.append(message)
                elif record.levelno == logging.ERROR:
                    harness.errors.append(message)

        async def fake_cli(**kwargs):
            self.calls.append(kwargs)
            result = self.results.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result

        async def fake_sleep(seconds):
            self.sleeps.append(seconds)
            self.events.append(f"sleep:{seconds}")

        self.handler = _Handler(level=logging.DEBUG)
        foreman.logger.addHandler(self.handler)
        self.old_level = foreman.logger.level
        foreman.logger.setLevel(logging.DEBUG)
        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", fake_cli)
        monkeypatch.setattr(foreman.asyncio, "sleep", fake_sleep)

    def close(self):
        foreman.logger.removeHandler(self.handler)
        foreman.logger.setLevel(self.old_level)


@pytest.fixture
def harness_factory(monkeypatch):
    created = []

    def make(results):
        harness = _Harness(monkeypatch, results)
        created.append(harness)
        return harness

    yield make
    for harness in created:
        harness.close()


def _recovery(api_retry_max=3, base=10, cap_minutes=60):
    return config_loader.RecoveryConfig(
        api_retry_max=api_retry_max,
        api_retry_base_delay_seconds=base,
        usage_limit_wait_cap_minutes=cap_minutes,
    )


async def _invoke(recovery=None, milestone_number=1, phase=1, project_path=Path("/proj")):
    return await _invoke_with_recovery(
        "do it",
        project_path=project_path,
        milestone_number=milestone_number,
        phase=phase,
        model="m",
        timeout=5,
        recovery=recovery or _recovery(),
        effort="high",
    )


WAITABLE = (1, "", "usage limit. retry-after: 5")
TRANSIENT_RESULT = (1, "", "API Error: 503")
OK = (0, "ok", "")


class TestInvokeWithRecovery:
    async def test_success_first_try(self, harness_factory):
        h = harness_factory([OK])
        assert await _invoke() == (0, "ok", "", False)
        assert h.sleeps == []
        assert len(h.calls) == 1

    async def test_fatal_no_retry(self, harness_factory):
        h = harness_factory([(1, "", "syntax error")])
        assert await _invoke() == (1, "", "syntax error", False)
        assert h.sleeps == []
        assert len(h.calls) == 1

    async def test_cli_called_with_keywords_and_persona(self, harness_factory, tmp_path):
        h = harness_factory([OK])
        await _invoke(project_path=tmp_path)
        assert len(h.calls) == 1
        kwargs = h.calls[0]
        assert kwargs["prompt"] == "do it"
        assert kwargs["project_path"] == str(tmp_path)
        assert kwargs["model"] == "m"
        assert kwargs["timeout"] == 5
        assert kwargs["effort"] == "high"
        assert kwargs["persona_file"] == str(
            Path(tmp_path) / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md"
        )

    async def test_persona_path_passed_on_every_call(self, harness_factory):
        h = harness_factory([TRANSIENT_RESULT, OK])
        await _invoke()
        expected = str(Path("/proj") / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md")
        assert [call["persona_file"] for call in h.calls] == [expected, expected]

    async def test_missing_persona_propagates(self, harness_factory):
        h = harness_factory([FileNotFoundError("coding-agent persona not found: /x")])
        with pytest.raises(FileNotFoundError):
            await _invoke()
        assert len(h.calls) == 1
        assert h.sleeps == []

    async def test_timeout_propagates(self, harness_factory):
        import asyncio

        h = harness_factory([asyncio.TimeoutError()])
        with pytest.raises(asyncio.TimeoutError):
            await _invoke()
        assert h.sleeps == []

    async def test_transient_then_success(self, harness_factory):
        h = harness_factory([TRANSIENT_RESULT, OK])
        assert await _invoke(milestone_number=4, phase=2) == (0, "ok", "", False)
        assert h.sleeps == [10]
        assert h.warnings == [
            "MILESTONE 4 Phase 2 transient API error (rc=1). Retrying in 10s (attempt 1/3)..."
        ]

    async def test_transient_exhaustion(self, harness_factory):
        h = harness_factory([TRANSIENT_RESULT] * 4)
        result = await _invoke(recovery=_recovery(api_retry_max=3))
        assert result == (1, "", "API Error: 503", False)
        assert h.sleeps == [10, 30, 90]
        assert len(h.calls) == 4

    async def test_waitable_usage_limit_logs_before_sleep_then_retries(self, harness_factory):
        h = harness_factory([(1, "", "usage limit. retry-after: 30"), OK])
        assert await _invoke() == (0, "ok", "", False)
        assert h.sleeps == [45]
        assert h.events == ["log:WARNING", "sleep:45"]
        assert h.warnings == ["MILESTONE 1 Phase 1 usage limit detected. Waiting 45s (cycle 1/2)..."]

    async def test_cap_boundary_waits(self, harness_factory):
        h = harness_factory([(1, "", "usage limit reached. retry-after: 3600"), OK])
        assert await _invoke() == (0, "ok", "", False)
        assert h.sleeps == [3615]
        assert len(h.calls) == 2

    async def test_over_cap_pauses(self, harness_factory):
        h = harness_factory([(1, "", "usage limit reached. retry-after: 3601")])
        rc, _, _, paused = await _invoke()
        assert (rc, paused) == (1, True)
        assert h.sleeps == []
        assert len(h.errors) == 1
        assert "reset=3601s cap=3600s" in h.errors[0]

    async def test_cycles_bound(self, harness_factory):
        h = harness_factory([WAITABLE] * 3)
        rc, _, _, paused = await _invoke()
        assert (rc, paused) == (1, True)
        assert h.sleeps == [20, 20]
        assert len(h.calls) == 3
        assert len(h.errors) == 1
        assert h.errors[0].startswith("===== FOREMAN PAUSED (usage limit)")

    async def test_banner_exact_equality(self, harness_factory):
        h = harness_factory([(1, "", "usage limit reached. retry-after: 3601")])
        await _invoke(milestone_number=7, phase=2)
        assert h.errors == [
            "===== FOREMAN PAUSED (usage limit) — milestone 7 Phase 2 ===== reset=3601s cap=3600s. "
            "Cursor NOT advanced; re-run the Foreman to resume from milestone 7. ======"
        ]

    async def test_unparseable_reset_banner(self, harness_factory):
        h = harness_factory([(1, "You've hit your session limit · resets 2pm (America/Merida)", "")])
        rc, _, _, paused = await _invoke()
        assert paused is True
        assert h.sleeps == []
        assert "reset=unknown" in h.errors[0]
        assert "reset=Nones" not in h.errors[0]

    async def test_no_event_emitted_on_pause(self, harness_factory, monkeypatch):
        recorded = []

        async def recorder(*args, **kwargs):
            recorded.append((args, kwargs))

        monkeypatch.setattr(observability, "log_event", recorder)
        harness_factory([(1, "", "usage limit reached. retry-after: 3601")])
        _, _, _, paused = await _invoke()
        assert paused is True
        assert recorded == []

    async def test_independent_budgets_transient_usage_transient(self, harness_factory):
        h = harness_factory([TRANSIENT_RESULT, WAITABLE, TRANSIENT_RESULT])
        rc, _, _, paused = await _invoke(recovery=_recovery(api_retry_max=1))
        assert rc != 0 and paused is False
        assert len(h.calls) == 3
        assert h.sleeps == [10, 20]

    async def test_independent_budgets_usage_transient_usage_transient(self, harness_factory):
        h = harness_factory([WAITABLE, TRANSIENT_RESULT, WAITABLE, TRANSIENT_RESULT])
        rc, _, _, paused = await _invoke(recovery=_recovery(api_retry_max=1))
        assert rc != 0 and paused is False
        assert len(h.calls) == 4
        assert h.sleeps == [20, 10, 20]

    async def test_independent_budgets_usage_exhausts_cycles(self, harness_factory):
        h = harness_factory([WAITABLE, TRANSIENT_RESULT, WAITABLE, TRANSIENT_RESULT, WAITABLE])
        rc, _, _, paused = await _invoke(recovery=_recovery(api_retry_max=3))
        assert rc != 0 and paused is True
        assert len(h.calls) == 5
        assert h.sleeps == [20, 10, 20, 30]
