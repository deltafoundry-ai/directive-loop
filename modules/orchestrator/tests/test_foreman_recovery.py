"""Tests for the Foreman build-recovery mechanism (M23): classifier, reset parser, retry wrapper."""

import logging
from collections import namedtuple
from pathlib import Path

import pytest

import app.orchestrator.foreman as foreman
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

USAGE_5 = (1, "", "usage limit. retry-after: 5")  # a 20 s wait (5 + 15 buffer)
TRANSIENT = (1, "", "API Error: 503")
OK = (0, "ok", "")


# --------------------------------------------------------------------------- helpers


class Harness:
    """Fake CLI + fake sleep + log recorder sharing one ordered event list."""

    def __init__(self, monkeypatch, results):
        self.results = list(results)
        self.calls: list = []
        self.sleeps: list = []
        self.events: list = []
        self.error_messages: list = []
        self.warning_messages: list = []

        async def fake_cli(
            *,
            prompt,
            project_path,
            model=None,
            timeout=None,
            effort=None,
            persona_file=None,
            **extra,
        ):
            self.calls.append(
                dict(
                    prompt=prompt,
                    project_path=project_path,
                    model=model,
                    timeout=timeout,
                    effort=effort,
                    persona_file=persona_file,
                    **extra,
                )
            )
            result = self.results.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result

        async def fake_sleep(seconds):
            self.sleeps.append(seconds)
            self.events.append(("sleep", seconds))

        harness = self

        class _Handler(logging.Handler):
            def emit(self, record):
                message = record.getMessage()
                harness.events.append(("log", message))
                if record.levelno == logging.ERROR:
                    harness.error_messages.append(message)
                elif record.levelno == logging.WARNING:
                    harness.warning_messages.append(message)

        self._handler = _Handler(level=logging.DEBUG)
        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", fake_cli)
        monkeypatch.setattr(foreman.asyncio, "sleep", fake_sleep)
        foreman.logger.addHandler(self._handler)
        monkeypatch.setattr(foreman.logger, "level", logging.DEBUG)
        monkeypatch.setattr(foreman.logger, "propagate", False)

    def close(self):
        foreman.logger.removeHandler(self._handler)

    async def run(self, recovery, *, milestone_number=1, phase=1, project_path=Path("/proj"), **kw):
        return await _invoke_with_recovery(
            "do the thing",
            project_path=project_path,
            milestone_number=milestone_number,
            phase=phase,
            model=kw.pop("model", None),
            timeout=kw.pop("timeout", None),
            recovery=recovery,
            **kw,
        )


@pytest.fixture
def make_harness(monkeypatch):
    made = []

    def _make(results):
        harness = Harness(monkeypatch, results)
        made.append(harness)
        return harness

    yield _make
    for harness in made:
        harness.close()


# --------------------------------------------------------------------------- classifier


class TestClassification:
    def test_signature_arity(self):
        assert len(_CLI_USAGE_LIMIT_SIGNATURES) == 12
        assert len(_CLI_TRANSIENT_API_SIGNATURES) == 14

    def test_enum_values_lowercase_and_str(self):
        assert _CliFailureClass.TRANSIENT_API == "transient_api"
        assert _CliFailureClass.USAGE_LIMIT == "usage_limit"
        assert _CliFailureClass.FATAL == "fatal"
        assert [m.value for m in _CliFailureClass] == ["transient_api", "usage_limit", "fatal"]
        assert _CliFailureClass("fatal") is _CliFailureClass.FATAL

    def test_returncode_zero_is_fatal_even_with_signatures(self):
        assert classify_cli_failure(0, "usage limit", "overloaded") is _CliFailureClass.FATAL

    def test_unrecognized_nonzero_is_fatal(self):
        assert classify_cli_failure(2, "something broke", "oops") is _CliFailureClass.FATAL

    def test_usage_signature(self):
        assert classify_cli_failure(1, "", "usage limit reached") is _CliFailureClass.USAGE_LIMIT
        assert classify_cli_failure(1, "HTTP 429", "") is _CliFailureClass.USAGE_LIMIT

    def test_transient_signature(self):
        assert classify_cli_failure(1, "API Error: 503", "") is _CliFailureClass.TRANSIENT_API
        assert classify_cli_failure(1, "HTTP 500 from upstream", "") is _CliFailureClass.TRANSIENT_API

    def test_500_trailing_space_not_token_count(self):
        assert classify_cli_failure(1, "used 5000 tokens", "") is _CliFailureClass.FATAL

    def test_connection_reset_is_transient_not_usage(self):
        assert (
            classify_cli_failure(1, "", "connection reset by peer") is _CliFailureClass.TRANSIENT_API
        )

    def test_git_reset_prose_is_fatal(self):
        assert classify_cli_failure(1, "I ran git reset --hard and it broke", "") is (
            _CliFailureClass.FATAL
        )

    def test_usage_beats_transient(self):
        assert (
            classify_cli_failure(1, "API Error: 503 overloaded", "usage limit reached")
            is _CliFailureClass.USAGE_LIMIT
        )

    def test_case_insensitive(self):
        assert classify_cli_failure(1, "", "Usage Limit Reached") is _CliFailureClass.USAGE_LIMIT
        assert classify_cli_failure(1, "", "API Overloaded") is _CliFailureClass.TRANSIENT_API

    @pytest.mark.parametrize("message", _OBSERVED_USAGE_LIMIT_MESSAGES)
    def test_observed_messages_classify_as_usage_limit(self, message):
        assert classify_cli_failure(1, message, "") is _CliFailureClass.USAGE_LIMIT

    def test_observed_corpus_shares_no_element_with_signatures(self):
        assert set(_OBSERVED_USAGE_LIMIT_MESSAGES).isdisjoint(set(_CLI_USAGE_LIMIT_SIGNATURES))


def test_classification_tail_bounding():
    assert _CLI_CLASSIFY_STDOUT_TAIL_CHARS == 500
    assert classify_cli_failure(1, "usage limit" + "x" * 600, "") is _CliFailureClass.FATAL
    assert classify_cli_failure(1, "x" * 600 + "usage limit", "") is _CliFailureClass.USAGE_LIMIT
    assert classify_cli_failure(1, "x" * 600, "usage limit") is _CliFailureClass.USAGE_LIMIT


# --------------------------------------------------------------------------- reset parser


class TestParseUsageResetSeconds:
    def test_stderr_defaults_to_empty(self):
        assert _parse_usage_reset_seconds("retry-after: 7") == 7

    @pytest.mark.parametrize(
        "text, expected",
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
        ],
    )
    def test_matches(self, text, expected):
        assert _parse_usage_reset_seconds(text) == expected

    @pytest.mark.parametrize(
        "text",
        ["resets in 1 hour", "try again in0s", "resets in30 minutes", "nothing here", ""],
    )
    def test_none(self, text):
        assert _parse_usage_reset_seconds(text) is None

    @pytest.mark.parametrize("message", _OBSERVED_USAGE_LIMIT_MESSAGES)
    def test_observed_clock_time_messages_parse_to_none(self, message):
        assert _parse_usage_reset_seconds(message) is None

    def test_pytest_summaries_in_stdout_tail_parse_to_none(self):
        assert _parse_usage_reset_seconds("1094 passed in 2.38s") is None
        assert _parse_usage_reset_seconds("===== 1110 passed, 3 warnings in 41.20s =====") is None

    def test_stderr_is_read(self):
        assert _parse_usage_reset_seconds("", "try again in 2 minutes") == 120

    def test_tail_bounding_pair(self):
        assert _parse_usage_reset_seconds("try again in 5 minutes ") == 300
        assert _parse_usage_reset_seconds("try again in 5 minutes " + "x" * 600) is None

    def test_unit_seconds_keys(self):
        assert len(foreman._UNIT_SECONDS) == 12
        assert "hour" not in foreman._UNIT_SECONDS
        assert "minute" not in foreman._UNIT_SECONDS
        assert "second" not in foreman._UNIT_SECONDS


# --------------------------------------------------------------------------- wrapper


def test_persona_relpath_is_a_path():
    assert isinstance(foreman._CODING_PERSONA_RELPATH, Path)
    assert foreman._CODING_PERSONA_RELPATH == Path("blueprints/personas/CLAUDE_CODING_AGENT.md")
    assert foreman._USAGE_WAIT_BUFFER_SECONDS == 15
    assert _USAGE_WAIT_MAX_CYCLES == 2


BANNER_7_2 = (
    "===== FOREMAN PAUSED (usage limit) — milestone 7 Phase 2 ===== "
    "reset=3601s cap=3600s. Cursor NOT advanced; "
    "re-run the Foreman to resume from milestone 7. ======"
)


class TestInvokeWithRecoveryFlows:
    async def test_success_first_try(self, make_harness):
        h = make_harness([OK])
        result = await h.run(Recovery(3, 10, 60))
        assert result == (0, "ok", "", False)
        assert h.sleeps == []
        assert len(h.calls) == 1

    async def test_fatal_returns_immediately(self, make_harness):
        h = make_harness([(2, "out", "err")])
        result = await h.run(Recovery(3, 10, 60))
        assert result == (2, "out", "err", False)
        assert h.sleeps == []
        assert len(h.calls) == 1

    async def test_transient_exhaustion_backoff(self, make_harness):
        h = make_harness([TRANSIENT] * 4)
        result = await h.run(Recovery(3, 10, 60), milestone_number=4, phase=2)
        assert result == (1, "", "API Error: 503", False)
        assert h.sleeps == [10, 30, 90]
        assert len(h.calls) == 4
        assert h.warning_messages == [
            "MILESTONE 4 Phase 2 transient API error (rc=1). Retrying in 10s (attempt 1/3)...",
            "MILESTONE 4 Phase 2 transient API error (rc=1). Retrying in 30s (attempt 2/3)...",
            "MILESTONE 4 Phase 2 transient API error (rc=1). Retrying in 90s (attempt 3/3)...",
        ]

    async def test_transient_then_success(self, make_harness):
        h = make_harness([TRANSIENT, OK])
        assert await h.run(Recovery(3, 10, 60)) == (0, "ok", "", False)
        assert h.sleeps == [10]

    async def test_waitable_usage_limit_at_cap(self, make_harness):
        h = make_harness([(1, "", "usage limit reached. retry-after: 3600"), OK])
        result = await h.run(Recovery(3, 10, 60))
        assert result == (0, "ok", "", False)
        assert h.sleeps == [3615]
        assert len(h.calls) == 2

    async def test_waitable_usage_limit_logs_before_sleep_then_retries(self, make_harness):
        h = make_harness([(1, "", "usage limit. retry-after: 30"), OK])
        result = await h.run(Recovery(3, 10, 60), milestone_number=3, phase=1)
        assert result == (0, "ok", "", False)
        assert h.events == [
            ("log", "MILESTONE 3 Phase 1 usage limit detected. Waiting 45s (cycle 1/2)..."),
            ("sleep", 45),
        ]

    async def test_cycles_bound(self, make_harness):
        h = make_harness([USAGE_5] * 3)
        result = await h.run(Recovery(3, 10, 60), milestone_number=7, phase=2)
        assert result[3] is True
        assert result[0] == 1
        assert h.sleeps == [20, 20]
        assert len(h.error_messages) == 1
        assert h.error_messages[0].startswith("===== FOREMAN PAUSED (usage limit) — milestone 7 Phase 2")
        assert "reset=5s cap=3600s" in h.error_messages[0]

    async def test_over_cap_pauses_without_sleep(self, make_harness):
        h = make_harness([(1, "", "usage limit reached. retry-after: 3601")])
        result = await h.run(Recovery(3, 10, 60))
        assert result[3] is True
        assert h.sleeps == []
        assert len(h.calls) == 1
        assert "reset=3601s cap=3600s" in h.error_messages[0]

    async def test_banner_exact_equality(self, make_harness):
        h = make_harness([(1, "", "usage limit reached. retry-after: 3601")])
        await h.run(Recovery(3, 10, 60), milestone_number=7, phase=2)
        assert h.error_messages == [BANNER_7_2]
        assert BANNER_7_2.endswith(" ======")
        assert BANNER_7_2.endswith("=" * 6)

    async def test_banner_unparseable_reset_renders_unknown(self, make_harness):
        h = make_harness([(1, "", "You've hit your session limit · resets 2pm (America/Merida)")])
        result = await h.run(Recovery(3, 10, 60), milestone_number=7, phase=2)
        assert result[3] is True
        assert h.sleeps == []
        assert h.error_messages == [
            "===== FOREMAN PAUSED (usage limit) — milestone 7 Phase 2 ===== "
            "reset=unknown cap=3600s. Cursor NOT advanced; "
            "re-run the Foreman to resume from milestone 7. ======"
        ]
        assert "Nones" not in h.error_messages[0]

    async def test_pause_emits_no_observability_event(self, make_harness, monkeypatch):
        recorded: list = []

        async def recorder(*args, **kwargs):
            recorded.append((args, kwargs))

        monkeypatch.setattr(foreman.observability, "log_event", recorder)
        h = make_harness([(1, "", "usage limit reached. retry-after: 3601")])
        result = await h.run(Recovery(3, 10, 60))
        assert result[3] is True
        assert recorded == []

    async def test_persona_forwarded_on_every_call(self, make_harness):
        h = make_harness([TRANSIENT, USAGE_5, OK])
        project = Path("/some/project")
        result = await h.run(Recovery(3, 10, 60), project_path=project)
        assert result == (0, "ok", "", False)
        expected = str(Path(project) / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md")
        assert len(h.calls) == 3
        assert [c["persona_file"] for c in h.calls] == [expected] * 3

    async def test_missing_persona_propagates_uncaught(self, make_harness):
        h = make_harness([FileNotFoundError("coding-agent persona not found: /x")])
        with pytest.raises(FileNotFoundError, match="coding-agent persona not found"):
            await h.run(Recovery(3, 10, 60))
        assert len(h.calls) == 1
        assert h.sleeps == []

    async def test_cli_called_by_keyword_with_forwarded_values(self, make_harness, monkeypatch):
        seen: list = []

        async def kw_only(*args, **kwargs):
            seen.append((args, kwargs))
            return OK

        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", kw_only)
        await _invoke_with_recovery(
            "PROMPT",
            project_path=Path("/p"),
            milestone_number=1,
            phase=1,
            model="m",
            timeout=33,
            recovery=Recovery(1, 1, 1),
            effort="high",
        )
        (args, kwargs), = seen
        assert args == ()
        assert kwargs["prompt"] == "PROMPT"
        assert kwargs["project_path"] == "/p"
        assert isinstance(kwargs["project_path"], str)
        assert kwargs["model"] == "m"
        assert kwargs["timeout"] == 33
        assert kwargs["effort"] == "high"

    async def test_timeout_error_propagates(self, make_harness):
        import asyncio

        h = make_harness([asyncio.TimeoutError()])
        with pytest.raises(asyncio.TimeoutError):
            await h.run(Recovery(3, 10, 60))
        assert h.sleeps == []


class TestIndependentBudgets:
    async def test_transient_usage_transient(self, make_harness):
        h = make_harness([TRANSIENT, USAGE_5, TRANSIENT])
        result = await h.run(Recovery(1, 10, 60))
        assert len(h.calls) == 3
        assert h.sleeps == [10, 20]
        assert result[0] != 0
        assert result[3] is False

    async def test_usage_transient_usage_transient(self, make_harness):
        h = make_harness([USAGE_5, TRANSIENT, USAGE_5, TRANSIENT])
        result = await h.run(Recovery(1, 10, 60))
        assert len(h.calls) == 4
        assert h.sleeps == [20, 10, 20]
        assert result == (1, "", "API Error: 503", False)

    async def test_usage_transient_usage_transient_usage_pauses(self, make_harness):
        h = make_harness([USAGE_5, TRANSIENT, USAGE_5, TRANSIENT, USAGE_5])
        result = await h.run(Recovery(3, 10, 60))
        assert len(h.calls) == 5
        assert h.sleeps == [20, 10, 20, 30]
        assert result[3] is True
