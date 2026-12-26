import asyncio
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

USAGE = _CliFailureClass.USAGE_LIMIT
TRANSIENT = _CliFailureClass.TRANSIENT_API
FATAL = _CliFailureClass.FATAL

_OBSERVED_USAGE_LIMIT_MESSAGES = [
    # cde-38-14 cycle-5 SD-04 M20, 2026-06-21 — .ai/foreman_session.log Phase-1 stdout
    "You've hit your session limit · resets 11:20am (America/Merida)",
    # cde-41-7 M18, 2026-09-06T18:11:42Z — .claude/<thread>.jsonl final assistant message
    "You've hit your session limit · resets 2pm (America/Merida)",
]


class TestClassification:
    def test_enum_values(self):
        assert issubclass(_CliFailureClass, str)
        assert _CliFailureClass.TRANSIENT_API.value == "transient_api"
        assert _CliFailureClass.USAGE_LIMIT.value == "usage_limit"
        assert _CliFailureClass.FATAL.value == "fatal"

    def test_signature_arity(self):
        assert len(_CLI_USAGE_LIMIT_SIGNATURES) == 12
        assert len(_CLI_TRANSIENT_API_SIGNATURES) == 14
        assert "500 " in _CLI_TRANSIENT_API_SIGNATURES
        assert "session limit" in _CLI_USAGE_LIMIT_SIGNATURES

    def test_observed_messages_classify_as_usage_limit(self):
        for message in _OBSERVED_USAGE_LIMIT_MESSAGES:
            assert classify_cli_failure(1, message, "") is USAGE
            assert classify_cli_failure(1, "", message) is USAGE
        assert set(_OBSERVED_USAGE_LIMIT_MESSAGES).isdisjoint(set(_CLI_USAGE_LIMIT_SIGNATURES))

    def test_connection_reset_is_transient_not_usage(self):
        assert classify_cli_failure(1, "", "connection reset by peer") is TRANSIENT

    def test_transient_signature(self):
        assert classify_cli_failure(1, "API Error: 503", "") is TRANSIENT

    def test_git_reset_prose_is_fatal(self):
        assert classify_cli_failure(1, "run git reset --hard to undo the commit", "") is FATAL

    def test_usage_beats_transient(self):
        assert classify_cli_failure(1, "usage limit reached", "overloaded") is USAGE

    def test_unrecognised_is_fatal(self):
        assert classify_cli_failure(1, "segfault", "boom") is FATAL

    def test_rc_zero_is_fatal_before_haystack_is_read(self):
        assert classify_cli_failure(0, "usage limit", "overloaded") is FATAL

    def test_haystack_is_lowercased(self):
        assert classify_cli_failure(1, "", "Usage Limit Reached") is USAGE
        assert classify_cli_failure(1, "", "API Overloaded") is TRANSIENT

    def test_tail_bound_value(self):
        assert _CLI_CLASSIFY_STDOUT_TAIL_CHARS == 500

    def test_signature_before_tail_is_fatal(self):
        assert classify_cli_failure(1, "usage limit" + "x" * 600, "") is FATAL

    def test_signature_after_padding_or_in_stderr(self):
        assert classify_cli_failure(1, "x" * 600 + "usage limit", "") is USAGE
        assert classify_cli_failure(1, "x" * 600, "usage limit") is USAGE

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
    def test_numeric_negatives_are_fatal(self, text):
        assert classify_cli_failure(1, text, "") is FATAL
        assert classify_cli_failure(1, "", text) is FATAL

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
    def test_numeric_positives_are_usage(self, text):
        assert classify_cli_failure(1, text, "") is USAGE

    @pytest.mark.parametrize(
        "text",
        [
            "API Error: 503",
            "upstream (503)",
            "HTTP 500 from upstream",
            "x.py:429: raised on HTTP 502",
            "lines 12 then HTTP 504",
            "done\n503 upstream",
            "on line \n503 y",
        ],
    )
    def test_numeric_positives_are_transient(self, text):
        assert classify_cli_failure(1, text, "") is TRANSIENT

    def test_code_opening_stdout_is_read_after_any_stderr(self):
        assert classify_cli_failure(1, "429", "some warning") is USAGE


class TestParseResetSeconds:
    def test_pytest_summaries_inside_tail_are_none(self):
        assert _parse_usage_reset_seconds("1094 passed in 2.38s") is None
        assert _parse_usage_reset_seconds("", "3 failed, 1094 passed in 2.38s") is None

    @pytest.mark.parametrize(
        "text,expected",
        [
            ("retry-after: 120", 120),
            ("Retry-After 120", 120),
            ("retry after: 90", 90),
            ("retry-after 45", 45),
            ("retry-after: 5 minutes", 5),
            ("retry-after: 30s", 30),
            ("try again in 5 minutes", 300),
            ("resets in 2 hours", 7200),
            ("resets in 2 h", 7200),
            ("Resets in 2 Hours", 7200),
            ("available in 90 secs", 90),
        ],
    )
    def test_values(self, text, expected):
        assert _parse_usage_reset_seconds(text) == expected

    def test_malformed_spacing_is_none(self):
        assert _parse_usage_reset_seconds("try again in0s") is None

    def test_clock_time_is_none(self):
        for message in _OBSERVED_USAGE_LIMIT_MESSAGES:
            assert _parse_usage_reset_seconds(message) is None

    def test_tail_bound_pair(self):
        assert _parse_usage_reset_seconds("try again in 5 minutes ") == 300
        assert _parse_usage_reset_seconds("try again in 5 minutes " + "x" * 600) is None

    def test_stderr_defaults_empty_and_is_read(self):
        assert _parse_usage_reset_seconds("retry-after: 7") == 7
        assert _parse_usage_reset_seconds("", "retry-after: 7") == 7

    def test_unit_table_shape(self):
        assert len(foreman._UNIT_SECONDS) == 12
        assert "second" not in foreman._UNIT_SECONDS


# --------------------------------------------------------------------------- wrapper

PROJECT = Path("/some/project")
BASE = config_loader.RecoveryConfig(
    api_retry_max=3, api_retry_base_delay_seconds=10, usage_limit_wait_cap_minutes=60
)
USAGE_5 = (1, "", "usage limit. retry-after: 5")
TRANSIENT_RESULT = (1, "", "API Error: 503")


class Harness:
    def __init__(self, monkeypatch, results):
        self.results = list(results)
        self.calls = []
        self.sleeps = []
        self.events = []  # ordered: ("log", message) / ("sleep", seconds)

        async def fake_cli(**kwargs):
            self.calls.append(kwargs)
            result = self.results.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result

        async def fake_sleep(seconds):
            self.sleeps.append(seconds)
            self.events.append(("sleep", seconds))

        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", fake_cli)
        monkeypatch.setattr(foreman.asyncio, "sleep", fake_sleep)


def _run(coro):
    return asyncio.run(coro)


def _invoke(recovery=BASE, **overrides):
    kwargs = dict(
        project_path=PROJECT,
        milestone_number=7,
        phase=2,
        model="m",
        timeout=30,
        recovery=recovery,
    )
    kwargs.update(overrides)
    return _run(_invoke_with_recovery("the prompt", **kwargs))


def _rec(**kw):
    return config_loader.RecoveryConfig(
        **{**BASE._asdict(), **kw}
    )


class TestInvokeWithRecovery:
    def test_success_first_try(self, monkeypatch):
        h = Harness(monkeypatch, [(0, "out", "err")])
        assert _invoke() == (0, "out", "err", False)
        assert len(h.calls) == 1 and h.sleeps == []

    def test_every_argument_by_keyword_with_persona(self, monkeypatch):
        h = Harness(monkeypatch, [(0, "", "")])
        _invoke(effort="high")
        assert h.calls == [
            {
                "prompt": "the prompt",
                "project_path": "/some/project",
                "model": "m",
                "timeout": 30,
                "effort": "high",
                "persona_file": "/some/project/blueprints/personas/CLAUDE_CODING_AGENT.md",
            }
        ]

    def test_persona_on_every_call(self, monkeypatch):
        h = Harness(monkeypatch, [TRANSIENT_RESULT, (0, "", "")])
        _invoke()
        assert len(h.calls) == 2
        assert {c["persona_file"] for c in h.calls} == {
            "/some/project/blueprints/personas/CLAUDE_CODING_AGENT.md"
        }

    def test_persona_relpath_is_a_path(self):
        assert foreman._CODING_PERSONA_RELPATH == Path(
            "blueprints/personas/CLAUDE_CODING_AGENT.md"
        )
        assert isinstance(foreman._CODING_PERSONA_RELPATH, Path)

    def test_fatal_no_retry(self, monkeypatch):
        h = Harness(monkeypatch, [(2, "o", "bad thing")])
        assert _invoke() == (2, "o", "bad thing", False)
        assert len(h.calls) == 1 and h.sleeps == []

    def test_transient_then_success(self, monkeypatch, caplog):
        h = Harness(monkeypatch, [TRANSIENT_RESULT, (0, "ok", "")])
        with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
            assert _invoke() == (0, "ok", "", False)
        assert h.sleeps == [10]
        assert [r.getMessage() for r in caplog.records] == [
            "MILESTONE 7 Phase 2 transient API error (rc=1). Retrying in 10s (attempt 1/3)..."
        ]

    def test_transient_exhausted_backoff(self, monkeypatch):
        h = Harness(monkeypatch, [TRANSIENT_RESULT] * 4)
        assert _invoke() == (1, "", "API Error: 503", False)
        assert h.sleeps == [10, 30, 90]
        assert len(h.calls) == 4

    def test_waitable_usage_limit_logs_before_sleep_then_retries(self, monkeypatch, caplog):
        h = Harness(monkeypatch, [(1, "", "usage limit. retry-after: 30"), (0, "ok", "")])

        class Recorder(logging.Handler):
            def emit(self, record):
                h.events.append(("log", record.getMessage()))

        handler = Recorder(level=logging.WARNING)
        foreman.logger.addHandler(handler)
        try:
            with caplog.at_level(logging.WARNING, logger=foreman.logger.name):
                assert _invoke() == (0, "ok", "", False)
        finally:
            foreman.logger.removeHandler(handler)
        assert h.events == [
            ("log", "MILESTONE 7 Phase 2 usage limit detected. Waiting 45s (cycle 1/2)..."),
            ("sleep", 45),
        ]

    def test_cycles_bound_pauses_after_two_waits(self, monkeypatch, caplog):
        h = Harness(monkeypatch, [USAGE_5] * 3)
        with caplog.at_level(logging.ERROR, logger=foreman.logger.name):
            result = _invoke()
        assert result == (1, "", "usage limit. retry-after: 5", True)
        assert h.sleeps == [20, 20]
        assert len(h.calls) == 3
        assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1

    def test_missing_persona_propagates(self, monkeypatch):
        h = Harness(
            monkeypatch,
            [FileNotFoundError("coding-agent persona not found: /x/y.md")],
        )
        with pytest.raises(FileNotFoundError):
            _invoke()
        assert len(h.calls) == 1 and h.sleeps == []

    def test_timeout_propagates(self, monkeypatch):
        h = Harness(monkeypatch, [asyncio.TimeoutError()])
        with pytest.raises(asyncio.TimeoutError):
            _invoke()
        assert len(h.calls) == 1 and h.sleeps == []

    def test_at_cap_waits(self, monkeypatch):
        h = Harness(
            monkeypatch,
            [(1, "", "usage limit reached. retry-after: 3600"), (0, "ok", "")],
        )
        assert _invoke() == (0, "ok", "", False)
        assert h.sleeps == [3615]
        assert len(h.calls) == 2

    def test_over_cap_pauses_with_exact_banner(self, monkeypatch, caplog):
        h = Harness(monkeypatch, [(1, "", "usage limit reached. retry-after: 3601")])
        with caplog.at_level(logging.DEBUG, logger=foreman.logger.name):
            result = _invoke()
        assert result == (1, "", "usage limit reached. retry-after: 3601", True)
        assert h.sleeps == []
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert errors == [
            "===== FOREMAN PAUSED (usage limit) — milestone 7 Phase 2 ===== "
            "reset=3601s cap=3600s. Cursor NOT advanced; re-run the Foreman to resume "
            "from milestone 7. ======"
        ]

    def test_unknown_reset_banner(self, monkeypatch, caplog):
        Harness(monkeypatch, [(1, _OBSERVED_USAGE_LIMIT_MESSAGES[0], "")])
        with caplog.at_level(logging.ERROR, logger=foreman.logger.name):
            result = _invoke()
        assert result[3] is True
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert "reset=unknown cap=3600s." in errors[0]
        assert "Nones" not in errors[0]

    def test_no_event_on_pause(self, monkeypatch):
        Harness(monkeypatch, [(1, "", "usage limit reached. retry-after: 3601")])
        recorded = []

        async def recorder(*args, **kwargs):
            recorded.append((args, kwargs))

        monkeypatch.setattr(observability, "log_event", recorder)
        assert _invoke()[3] is True
        assert recorded == []

    def test_transient_usage_transient_three_calls(self, monkeypatch):
        h = Harness(monkeypatch, [TRANSIENT_RESULT, USAGE_5, TRANSIENT_RESULT])
        rc, _, _, paused = _invoke(recovery=_rec(api_retry_max=1))
        assert rc != 0 and paused is False
        assert len(h.calls) == 3
        assert h.sleeps == [10, 20]

    def test_usage_transient_usage_transient_four_calls(self, monkeypatch):
        h = Harness(monkeypatch, [USAGE_5, TRANSIENT_RESULT, USAGE_5, TRANSIENT_RESULT])
        rc, _, stderr, paused = _invoke(recovery=_rec(api_retry_max=1))
        assert rc != 0 and paused is False
        assert stderr == "API Error: 503"
        assert len(h.calls) == 4
        assert h.sleeps == [20, 10, 20]

    def test_budgets_do_not_reset_each_other_five_calls(self, monkeypatch):
        h = Harness(
            monkeypatch,
            [USAGE_5, TRANSIENT_RESULT, USAGE_5, TRANSIENT_RESULT, USAGE_5],
        )
        rc, _, _, paused = _invoke(recovery=_rec(api_retry_max=3))
        assert paused is True and rc != 0
        assert len(h.calls) == 5
        assert h.sleeps == [20, 10, 20, 30]
