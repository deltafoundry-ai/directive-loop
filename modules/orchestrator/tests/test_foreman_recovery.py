"""Tests for the Foreman build-recovery helpers in ``app.orchestrator.foreman``: the CLI-failure
classifier, the trigger-anchored reset-window parser and the ``_invoke_with_recovery`` wrapper.

``tools.invoke_claude_cli`` and ``asyncio.sleep`` are always faked; no test reaches the real CLI.
"""
import logging
from pathlib import Path
from typing import Any

import pytest

import app.core.config_loader as config_loader
import app.orchestrator.foreman as foreman
from app.orchestrator.foreman import (
    _CLI_CLASSIFY_STDOUT_TAIL_CHARS,
    _CLI_TRANSIENT_API_SIGNATURES,
    _CLI_USAGE_LIMIT_SIGNATURES,
    _CliFailureClass,
    _invoke_with_recovery,
    _parse_usage_reset_seconds,
    classify_cli_failure,
)

# Real CLI messages, transcribed verbatim; each entry names its build, date, file and location.
_OBSERVED_USAGE_LIMIT_MESSAGES = [
    # cde-38-14 cycle-5 SD-04 M20, 2026-06-21 — .ai/foreman_session.log Phase-1 stdout
    "You've hit your session limit · resets 11:20am (America/Merida)",
    # cde-41-7 M18, 2026-09-06T18:11:42Z — .claude/<thread>.jsonl final assistant message
    "You've hit your session limit · resets 2pm (America/Merida)",
]

TRANSIENT = (1, "", "503 overloaded")
OK = (0, "ok", "")


def _recovery(
    api_retry_max: int = 3, base: int = 10, cap_minutes: int = 60
) -> config_loader.RecoveryConfig:
    return config_loader.RecoveryConfig(
        api_retry_max=api_retry_max,
        api_retry_base_delay_seconds=base,
        usage_limit_wait_cap_minutes=cap_minutes,
    )


class _Harness:
    """Scripted CLI results plus one ordered record of log lines and sleeps."""

    def __init__(self, results: list, *, repeat_last: bool = False) -> None:
        self.results = list(results)
        self.repeat_last = repeat_last
        self.calls: list[dict] = []
        self.sleeps: list[Any] = []
        self.events: list[str] = []

    async def cli(self, **kwargs: Any) -> tuple:
        self.calls.append(kwargs)
        if self.repeat_last and len(self.results) == 1:
            return self.results[0]
        return self.results.pop(0)

    async def sleep(self, delay: Any) -> None:
        self.sleeps.append(delay)
        self.events.append(f"sleep:{delay}")


class _OrderHandler(logging.Handler):
    def __init__(self, harness: _Harness) -> None:
        super().__init__(level=logging.DEBUG)
        self.harness = harness
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
        self.harness.events.append(f"log:{record.getMessage()}")


@pytest.fixture
def make_harness(monkeypatch: pytest.MonkeyPatch):
    handlers: list[_OrderHandler] = []

    def _make(results: list, *, repeat_last: bool = False) -> tuple[_Harness, _OrderHandler]:
        harness = _Harness(results, repeat_last=repeat_last)
        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", harness.cli)
        monkeypatch.setattr(foreman.asyncio, "sleep", harness.sleep)
        handler = _OrderHandler(harness)
        foreman.logger.addHandler(handler)
        handlers.append(handler)
        return harness, handler

    yield _make
    for handler in handlers:
        foreman.logger.removeHandler(handler)


async def _invoke(
    tmp_path: Path,
    recovery: config_loader.RecoveryConfig | None = None,
    *,
    milestone_number: int = 1,
    phase: int = 1,
    **kwargs: Any,
) -> tuple:
    return await _invoke_with_recovery(
        kwargs.pop("prompt", "do the work"),
        project_path=tmp_path,
        milestone_number=milestone_number,
        phase=phase,
        model=kwargs.pop("model", "m"),
        timeout=kwargs.pop("timeout", 30),
        recovery=recovery if recovery is not None else _recovery(),
        **kwargs,
    )


def _errors(handler: _OrderHandler) -> list[str]:
    return [r.getMessage() for r in handler.records if r.levelno == logging.ERROR]


# --------------------------------------------------------------------------- classification


class TestClassification:
    def test_failure_class_values(self) -> None:
        assert issubclass(_CliFailureClass, str)
        assert _CliFailureClass.TRANSIENT_API.value == "transient_api"
        assert _CliFailureClass.USAGE_LIMIT.value == "usage_limit"
        assert _CliFailureClass.FATAL.value == "fatal"

    def test_signature_arity(self) -> None:
        assert len(_CLI_USAGE_LIMIT_SIGNATURES) == 12
        assert len(_CLI_TRANSIENT_API_SIGNATURES) == 14
        assert "session limit" in _CLI_USAGE_LIMIT_SIGNATURES
        assert "500 " in _CLI_TRANSIENT_API_SIGNATURES

    def test_classification_classes(self) -> None:
        assert classify_cli_failure(1, "", "usage limit reached") == _CliFailureClass.USAGE_LIMIT
        assert classify_cli_failure(1, "", "Usage Limit Reached") == _CliFailureClass.USAGE_LIMIT
        assert classify_cli_failure(1, "", "API Overloaded") == _CliFailureClass.TRANSIENT_API
        assert classify_cli_failure(1, "", "API Error: 503") == _CliFailureClass.TRANSIENT_API
        assert (
            classify_cli_failure(1, "", "HTTP 500 from upstream") == _CliFailureClass.TRANSIENT_API
        )
        assert classify_cli_failure(1, "", "used 5000 tokens") == _CliFailureClass.FATAL
        assert classify_cli_failure(1, "", "unknown error occurred") == _CliFailureClass.FATAL
        assert classify_cli_failure(0, "usage limit", "overloaded") == _CliFailureClass.FATAL
        assert (
            classify_cli_failure(1, "", "503 overloaded usage limit")
            == _CliFailureClass.USAGE_LIMIT
        )

    def test_transient_signature(self) -> None:
        assert classify_cli_failure(1, "", "API Error: 503") == _CliFailureClass.TRANSIENT_API

    def test_connection_reset_is_transient_not_usage(self) -> None:
        assert (
            classify_cli_failure(1, "", "connection reset by peer")
            == _CliFailureClass.TRANSIENT_API
        )

    def test_git_reset_prose_is_fatal(self) -> None:
        assert classify_cli_failure(1, "I ran git reset --hard", "") == _CliFailureClass.FATAL
        assert classify_cli_failure(1, "", "I ran git reset --hard") == _CliFailureClass.FATAL

    def test_tail_bounding(self) -> None:
        assert classify_cli_failure(1, "usage limit" + "x" * 600, "") == _CliFailureClass.FATAL
        assert (
            classify_cli_failure(1, "x" * 600 + "usage limit", "") == _CliFailureClass.USAGE_LIMIT
        )
        assert (
            classify_cli_failure(1, "", "usage limit" + "x" * 600) == _CliFailureClass.USAGE_LIMIT
        )
        assert _CLI_CLASSIFY_STDOUT_TAIL_CHARS == 500

    def test_observed_messages_classify_as_usage_limit(self) -> None:
        for message in _OBSERVED_USAGE_LIMIT_MESSAGES:
            assert classify_cli_failure(1, message, "") == _CliFailureClass.USAGE_LIMIT
            assert classify_cli_failure(1, "", message) == _CliFailureClass.USAGE_LIMIT
        assert set(_OBSERVED_USAGE_LIMIT_MESSAGES).isdisjoint(set(_CLI_USAGE_LIMIT_SIGNATURES))


# --------------------------------------------------------------------------- reset parsing


class TestResetParsing:
    def test_pytest_summaries_in_stdout_tail_parse_to_none(self) -> None:
        assert _parse_usage_reset_seconds("1094 passed in 2.38s") is None
        assert _parse_usage_reset_seconds("===== 1110 passed, 3 warnings in 41.20s =====") is None

    def test_parse_reset_seconds_matches(self) -> None:
        assert _parse_usage_reset_seconds("retry-after: 120") == 120
        assert _parse_usage_reset_seconds("Retry-After 120") == 120
        assert _parse_usage_reset_seconds("retry after: 90") == 90
        assert _parse_usage_reset_seconds("retry-after 45") == 45
        assert _parse_usage_reset_seconds("retry-after: 5 minutes") == 5
        assert _parse_usage_reset_seconds("try again in 5 minutes") == 300
        assert _parse_usage_reset_seconds("resets in 2 h") == 7200
        assert _parse_usage_reset_seconds("resets in 2 hours") == 7200
        assert _parse_usage_reset_seconds("Resets in 2 Hours") == 7200
        assert _parse_usage_reset_seconds("try again in 5 minutes; retry-after: 120") == 120

    def test_parse_reset_seconds_reads_stderr(self) -> None:
        assert _parse_usage_reset_seconds("", "retry-after: 30") == 30

    def test_parse_reset_seconds_none(self) -> None:
        assert _parse_usage_reset_seconds("resets in 1 hour") is None
        assert _parse_usage_reset_seconds("try again in0s") is None
        assert _parse_usage_reset_seconds("resets in30 minutes") is None
        assert _parse_usage_reset_seconds("no reset pattern here") is None

    def test_parse_reset_seconds_tail_bound(self) -> None:
        assert _parse_usage_reset_seconds("try again in 5 minutes ") == 300
        assert _parse_usage_reset_seconds("try again in 5 minutes " + "x" * 600, "") is None

    def test_observed_clock_time_messages_parse_to_none(self) -> None:
        assert (
            _parse_usage_reset_seconds(
                "You've hit your session limit · resets 2pm (America/Merida)"
            )
            is None
        )
        for message in _OBSERVED_USAGE_LIMIT_MESSAGES:
            assert _parse_usage_reset_seconds(message) is None


# --------------------------------------------------------------------------- recovery wrapper


class TestInvokeWithRecovery:
    async def test_invoke_success_first_try(self, make_harness, tmp_path: Path) -> None:
        harness, _ = make_harness([(0, "output", "")])
        assert await _invoke(tmp_path) == (0, "output", "", False)
        assert harness.sleeps == []
        assert len(harness.calls) == 1

    async def test_invoke_fatal_no_retry(self, make_harness, tmp_path: Path) -> None:
        harness, _ = make_harness([(1, "", "fatal syntax error")])
        assert await _invoke(tmp_path) == (1, "", "fatal syntax error", False)
        assert harness.sleeps == []
        assert len(harness.calls) == 1

    async def test_invoke_transient_retry_success(self, make_harness, tmp_path: Path) -> None:
        harness, handler = make_harness([TRANSIENT, OK])
        assert await _invoke(tmp_path) == (0, "ok", "", False)
        assert harness.sleeps == [10]
        warnings = [r.getMessage() for r in handler.records if r.levelno == logging.WARNING]
        assert warnings == [
            "MILESTONE 1 Phase 1 transient API error (rc=1). Retrying in 10s (attempt 1/3)..."
        ]

    async def test_invoke_transient_exhausted(self, make_harness, tmp_path: Path) -> None:
        harness, handler = make_harness([TRANSIENT], repeat_last=True)
        result = await _invoke(tmp_path, _recovery(api_retry_max=3, base=10))
        assert result == (1, "", "503 overloaded", False)
        assert harness.sleeps == [10, 30, 90]
        assert len(harness.calls) == 4
        assert _errors(handler) == []

    async def test_waitable_usage_limit_logs_before_sleep_then_retries(
        self, make_harness, tmp_path: Path
    ) -> None:
        harness, _ = make_harness([(1, "", "usage limit reached. retry-after: 30"), OK])
        assert await _invoke(tmp_path) == (0, "ok", "", False)
        assert harness.sleeps == [45]
        assert harness.events == [
            "log:MILESTONE 1 Phase 1 usage limit detected. Waiting 45s (cycle 1/2)...",
            "sleep:45",
        ]

    async def test_waitability_at_cap(self, make_harness, tmp_path: Path) -> None:
        harness, handler = make_harness([(1, "", "usage limit reached. retry-after: 3600"), OK])
        result = await _invoke(tmp_path, _recovery(cap_minutes=60))
        assert result == (0, "ok", "", False)
        assert harness.sleeps == [3615]
        assert len(harness.calls) == 2
        assert _errors(handler) == []

    async def test_unwaitable_beyond_cap(self, make_harness, tmp_path: Path) -> None:
        harness, handler = make_harness([(1, "", "usage limit reached. retry-after: 3601")])
        result = await _invoke(tmp_path, _recovery(cap_minutes=60))
        assert result == (1, "", "usage limit reached. retry-after: 3601", True)
        assert harness.sleeps == []
        assert len(harness.calls) == 1
        errors = _errors(handler)
        assert len(errors) == 1
        assert "reset=3601s cap=3600s" in errors[0]

    async def test_usage_limit_max_cycles_bound(self, make_harness, tmp_path: Path) -> None:
        msg = (1, "", "usage limit. retry-after: 5")
        harness, handler = make_harness([msg, msg, msg])
        result = await _invoke(tmp_path)
        assert result == (1, "", "usage limit. retry-after: 5", True)
        assert harness.sleeps == [20, 20]
        assert len(harness.calls) == 3
        assert _errors(handler) == [
            "===== FOREMAN PAUSED (usage limit) — milestone 1 Phase 1 ===== reset=5s cap=3600s. "
            "Cursor NOT advanced; re-run the Foreman to resume from milestone 1. ======"
        ]

    async def test_pause_emits_no_observability_event(
        self, make_harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorded: list = []

        async def spy(*args: Any, **kwargs: Any) -> None:
            recorded.append((args, kwargs))

        monkeypatch.setattr(foreman.observability, "log_event", spy)
        make_harness([(1, "", "usage limit reached. retry-after: 3601")])
        result = await _invoke(tmp_path, _recovery(cap_minutes=60))
        assert result[3] is True
        assert recorded == []

    async def test_banner_formatting_exact(self, make_harness, tmp_path: Path) -> None:
        _, handler = make_harness([(1, "", "usage limit reached. retry-after: 3601")])
        result = await _invoke(
            tmp_path, _recovery(cap_minutes=60), milestone_number=7, phase=2
        )
        assert result[3] is True
        assert _errors(handler) == [
            "===== FOREMAN PAUSED (usage limit) — milestone 7 Phase 2 ===== reset=3601s "
            "cap=3600s. Cursor NOT advanced; re-run the Foreman to resume from milestone 7. "
            "======"
        ]

    async def test_banner_unknown_reset(self, make_harness, tmp_path: Path) -> None:
        clock = _OBSERVED_USAGE_LIMIT_MESSAGES[1]
        harness, handler = make_harness([(1, clock, "")])
        result = await _invoke(
            tmp_path, _recovery(cap_minutes=60), milestone_number=7, phase=2
        )
        assert result == (1, clock, "", True)
        assert harness.sleeps == []
        errors = _errors(handler)
        assert errors == [
            "===== FOREMAN PAUSED (usage limit) — milestone 7 Phase 2 ===== reset=unknown "
            "cap=3600s. Cursor NOT advanced; re-run the Foreman to resume from milestone 7. "
            "======"
        ]
        assert "reset=None" not in errors[0]
        assert "reset=Nones" not in errors[0]

    async def test_independent_retry_budgets(self, make_harness, tmp_path: Path) -> None:
        usage = (1, "", "usage limit. retry-after: 5")

        harness, _ = make_harness([TRANSIENT, usage, TRANSIENT])
        result = await _invoke(tmp_path, _recovery(api_retry_max=1))
        assert len(harness.calls) == 3
        assert harness.sleeps == [10, 20]
        assert result == (1, "", "503 overloaded", False)

        harness, _ = make_harness([usage, TRANSIENT, usage, TRANSIENT])
        result = await _invoke(tmp_path, _recovery(api_retry_max=1))
        assert len(harness.calls) == 4
        assert harness.sleeps == [20, 10, 20]
        assert result == (1, "", "503 overloaded", False)

    async def test_missing_persona_propagates(
        self, make_harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness, _ = make_harness([])
        calls: list[dict] = []

        async def raising(**kwargs: Any) -> tuple:
            calls.append(kwargs)
            raise FileNotFoundError("coding-agent persona not found: /x")

        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", raising)
        with pytest.raises(FileNotFoundError, match="coding-agent persona not found"):
            await _invoke(tmp_path)
        assert len(calls) == 1
        assert harness.sleeps == []

    async def test_timeout_propagates(
        self, make_harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        harness, _ = make_harness([])

        async def timing_out(**kwargs: Any) -> tuple:
            raise TimeoutError()

        monkeypatch.setattr(foreman.tools, "invoke_claude_cli", timing_out)
        with pytest.raises(TimeoutError):
            await _invoke(tmp_path)
        assert harness.sleeps == []

    async def test_all_kwargs_forwarded_to_cli(self, make_harness, tmp_path: Path) -> None:
        harness, _ = make_harness([TRANSIENT, OK])
        await _invoke(tmp_path, prompt="the prompt", model="mdl", timeout=99, effort="high")
        assert len(harness.calls) == 2
        expected = {
            "prompt": "the prompt",
            "project_path": str(tmp_path),
            "model": "mdl",
            "timeout": 99,
            "effort": "high",
            "persona_file": str(tmp_path / "blueprints" / "personas" / "CLAUDE_CODING_AGENT.md"),
        }
        for call in harness.calls:
            assert call == expected

    async def test_effort_defaults_to_none(self, make_harness, tmp_path: Path) -> None:
        harness, _ = make_harness([OK])
        await _invoke(tmp_path)
        assert harness.calls[0]["effort"] is None

    def test_persona_relpath_is_a_path(self) -> None:
        assert isinstance(foreman._CODING_PERSONA_RELPATH, Path)
        assert foreman._CODING_PERSONA_RELPATH == Path(
            "blueprints/personas/CLAUDE_CODING_AGENT.md"
        )
