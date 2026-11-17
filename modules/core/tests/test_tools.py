"""Tests for app.core.tools: execution wrappers, process-group discipline, env scrubbing."""

import asyncio
import inspect
import os
import signal
import stat
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.core
from app.core import tools
from app.core.tools import (
    _CLAUDE_SESSION_PREFIX,
    _CLAUDE_SESSION_VARS,
    _DEAD_OTEL_VARS,
    _FOREMAN_SESSION_VAR,
    _REAP_TIMEOUT_SECONDS,
    _SHELL_GUARD_VAR,
    _TRACING_VARS,
    _communicate_or_kill_group,
    _is_calling_session_var,
    execute_command_in_container,
    invoke_claude_cli,
)


# --------------------------------------------------------------------------- helpers


class FakeProcess:
    def __init__(self, returncode=0, stdout=b"", stderr=b"", pid=424242):
        self.returncode = returncode
        self.pid = pid
        self._out = stdout
        self._err = stderr

    async def communicate(self):
        return self._out, self._err

    async def wait(self):
        return self.returncode


class Spawn:
    """Captures create_subprocess_exec calls and returns a FakeProcess."""

    def __init__(self, process=None):
        self.process = process or FakeProcess()
        self.calls = []

    async def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.process

    @property
    def args(self):
        return list(self.calls[-1][0])

    @property
    def kwargs(self):
        return self.calls[-1][1]


@pytest.fixture
def spawn(monkeypatch):
    s = Spawn()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", s)
    return s


def _process_is_dead(pid: int) -> bool:
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return True
    state = text.rsplit(")", 1)[1].split()[0]
    return state == "Z"


async def _wait_dead(pid: int, limit: float = 3.0) -> bool:
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if _process_is_dead(pid):
            return True
        await asyncio.sleep(0.02)
    return _process_is_dead(pid)


async def _read_pid(path: Path, limit: float = 5.0) -> int:
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if path.exists():
            text = path.read_text().strip()
            if text:
                return int(text)
        await asyncio.sleep(0.02)
    raise AssertionError(f"grandchild pid file {path} never appeared")


def _write_script(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


HANG_BODY = 'sleep 30 &\necho $! > "$(dirname "$0")/grandchild.pid"\nexec sleep 30\n'


# --------------------------------------------------------------------------- real subprocess


class TestProcessGroupDiscipline:
    async def test_a_cli_hang_held_by_a_grandchild_is_bounded(self, tmp_path):
        fake = _write_script(tmp_path / "fake_claude", HANG_BODY)
        start = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await invoke_claude_cli("hi", str(tmp_path), claude_cli_path=str(fake), timeout=0.5)
        assert time.monotonic() - start < 0.5 + _REAP_TIMEOUT_SECONDS + 1
        pid = await _read_pid(tmp_path / "grandchild.pid")
        assert await _wait_dead(pid)

    async def test_a_container_command_hang_held_by_a_grandchild_is_bounded(
        self, tmp_path, monkeypatch
    ):
        _write_script(tmp_path / "docker", HANG_BODY)
        monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
        start = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await execute_command_in_container("c", "true", timeout=0.5)
        assert time.monotonic() - start < 0.5 + _REAP_TIMEOUT_SECONDS + 1
        pid = await _read_pid(tmp_path / "grandchild.pid")
        assert await _wait_dead(pid)

    async def test_cancelling_the_cli_kills_its_process_group(self, tmp_path):
        fake = _write_script(tmp_path / "fake_claude", HANG_BODY)
        task = asyncio.create_task(
            invoke_claude_cli("hi", str(tmp_path), claude_cli_path=str(fake), timeout=30)
        )
        pid = await _read_pid(tmp_path / "grandchild.pid")
        assert not _process_is_dead(pid)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await _wait_dead(pid)

    async def test_both_wrappers_start_the_child_in_its_own_session(self, spawn):
        await invoke_claude_cli("hi", "/tmp", timeout=5)
        assert spawn.kwargs["start_new_session"] is True
        await execute_command_in_container("c", "true", timeout=5)
        assert spawn.kwargs["start_new_session"] is True


class TestCommunicateOrKillGroup:
    async def test_timeout_kills_group_reaps_once_and_reraises(self, monkeypatch):
        process = MagicMock()
        process.pid = 4321
        process.communicate = AsyncMock(side_effect=asyncio.TimeoutError)
        process.wait = AsyncMock(return_value=-9)
        killpg = MagicMock(side_effect=ProcessLookupError)
        monkeypatch.setattr(os, "killpg", killpg)

        with pytest.raises(asyncio.TimeoutError):
            await _communicate_or_kill_group(process, timeout=1)

        killpg.assert_called_once_with(4321, signal.SIGKILL)
        assert process.wait.await_count == 1

    async def test_cancellation_kills_group_and_reraises(self, monkeypatch):
        process = MagicMock()
        process.pid = 99
        process.communicate = AsyncMock(side_effect=asyncio.CancelledError)
        process.wait = AsyncMock(return_value=-9)
        killpg = MagicMock()
        monkeypatch.setattr(os, "killpg", killpg)

        with pytest.raises(asyncio.CancelledError):
            await _communicate_or_kill_group(process, timeout=1)

        killpg.assert_called_once_with(99, signal.SIGKILL)
        assert process.wait.await_count == 1

    async def test_hung_reap_is_bounded_and_timeout_still_reraises(self, monkeypatch):
        async def never():
            await asyncio.Event().wait()

        process = MagicMock()
        process.pid = 7
        process.communicate = AsyncMock(side_effect=asyncio.TimeoutError)
        process.wait = never
        monkeypatch.setattr(os, "killpg", MagicMock())
        monkeypatch.setattr(tools, "_REAP_TIMEOUT_SECONDS", 0.05)

        start = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await _communicate_or_kill_group(process, timeout=1)
        assert time.monotonic() - start < 1.0

    async def test_success_returns_output_without_killing(self, monkeypatch):
        killpg = MagicMock()
        monkeypatch.setattr(os, "killpg", killpg)
        result = await _communicate_or_kill_group(FakeProcess(stdout=b"a", stderr=b"b"), 1)
        assert result == (b"a", b"b")
        killpg.assert_not_called()


# --------------------------------------------------------------------------- invariants


def test_reap_timeout_is_two_seconds():
    assert _REAP_TIMEOUT_SECONDS == 2


def test_container_timeout_default_is_300():
    assert inspect.signature(execute_command_in_container).parameters["timeout"].default == 300


def test_constants_by_value():
    assert _TRACING_VARS == ("TRACE_TO_LANGSMITH", "CC_LANGSMITH_API_KEY", "CC_LANGSMITH_PROJECT")
    assert _FOREMAN_SESSION_VAR == "DELTA_FOREMAN_SESSION"
    assert _SHELL_GUARD_VAR == "DELTA_SHELL_GUARD"
    assert _CLAUDE_SESSION_VARS == ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT")
    assert _CLAUDE_SESSION_PREFIX == "CLAUDE_CODE_"
    assert len(_DEAD_OTEL_VARS) == 7
    assert _DEAD_OTEL_VARS[0] == "CLAUDE_CODE_ENABLE_TELEMETRY"
    assert _DEAD_OTEL_VARS[-1] == "OTEL_LOG_USER_PROMPTS"


def test_is_calling_session_var():
    for name in (
        "DELTA_SHELL_GUARD",
        "CLAUDECODE",
        "CLAUDE_PID",
        "CLAUDE_EFFORT",
        "CLAUDE_CODE_ENTRYPOINT",
    ):
        assert _is_calling_session_var(name) is True
    for name in ("CLAUDE_API_KEY", "CLAUDE_CONFIG_DIR", "PATH", "CLAUDE_CODE", "CLAUDE"):
        assert _is_calling_session_var(name) is False


def test_tools_has_no_logger():
    assert not hasattr(tools, "logger")
    assert not hasattr(tools, "logging")


def test_exports_are_the_tools_functions():
    assert app.core.execute_command_in_container is execute_command_in_container
    assert app.core.invoke_claude_cli is invoke_claude_cli
    assert tools.get_foreman_timeout is app.core.get_foreman_timeout


# --------------------------------------------------------------------------- decoding / exit codes


class TestDecoding:
    async def test_cli_preserves_exit_code_and_output(self, spawn):
        spawn.process = FakeProcess(returncode=1, stdout=b"o", stderr=b"e")
        assert await invoke_claude_cli("p", "/tmp", timeout=5) == (1, "o", "e")

    async def test_container_preserves_exit_code_and_output(self, spawn):
        spawn.process = FakeProcess(returncode=3, stdout=b"o", stderr=b"e")
        assert await execute_command_in_container("c", "x", timeout=5) == (3, "o", "e")

    async def test_none_returncode_becomes_zero(self, spawn):
        spawn.process = FakeProcess(returncode=None, stdout=b"o")
        assert await invoke_claude_cli("p", "/tmp", timeout=5) == (0, "o", "")

    async def test_valid_utf8_decodes(self, spawn):
        spawn.process = FakeProcess(stdout="héllo ✓".encode(), stderr="ü".encode())
        assert await invoke_claude_cli("p", "/tmp", timeout=5) == (0, "héllo ✓", "ü")

    async def test_invalid_utf8_is_strict_in_both_wrappers(self, spawn):
        spawn.process = FakeProcess(stdout=b"\xff\xfe")
        with pytest.raises(UnicodeDecodeError):
            await invoke_claude_cli("p", "/tmp", timeout=5)
        with pytest.raises(UnicodeDecodeError):
            await execute_command_in_container("c", "x", timeout=5)


# --------------------------------------------------------------------------- container command


class TestContainerCommand:
    async def test_basic_args(self, spawn):
        await execute_command_in_container("cont", "ls -la")
        assert spawn.args == ["docker", "exec", "cont", "sh", "-c", "ls -la"]
        assert spawn.kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert spawn.kwargs["stdout"] == asyncio.subprocess.PIPE
        assert spawn.kwargs["stderr"] == asyncio.subprocess.PIPE

    async def test_workdir(self, spawn):
        await execute_command_in_container("cont", "ls", workdir="some/dir")
        assert spawn.args == ["docker", "exec", "-w", "some/dir", "cont", "sh", "-c", "ls"]

    async def test_empty_workdir_is_preserved(self, spawn):
        await execute_command_in_container("cont", "ls", workdir="")
        assert spawn.args == ["docker", "exec", "-w", "", "cont", "sh", "-c", "ls"]

    async def test_no_tty_flag_and_default_timeout_forwarded(self, spawn, monkeypatch):
        seen = {}

        async def fake_comm(process, timeout):
            seen["timeout"] = timeout
            return b"", b""

        monkeypatch.setattr(tools, "_communicate_or_kill_group", fake_comm)
        await execute_command_in_container("cont", "ls")
        assert "-t" not in spawn.args
        assert seen["timeout"] == 300


# --------------------------------------------------------------------------- claude CLI args


class TestCliArguments:
    async def test_minimal_args(self, spawn):
        await invoke_claude_cli("hello", "/proj", timeout=5)
        assert spawn.args == ["claude", "-p", "hello", "--dangerously-skip-permissions"]
        assert spawn.args[3] == "--dangerously-skip-permissions"
        assert spawn.kwargs["cwd"] == "/proj"
        assert spawn.kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert spawn.kwargs["stdout"] == asyncio.subprocess.PIPE
        assert spawn.kwargs["stderr"] == asyncio.subprocess.PIPE
        assert spawn.kwargs["start_new_session"] is True

    async def test_custom_cli_path(self, spawn):
        await invoke_claude_cli("hello", "/proj", claude_cli_path="/x/claude", timeout=5)
        assert spawn.args[0] == "/x/claude"

    async def test_model_long_form(self, spawn):
        await invoke_claude_cli("p", "/proj", model="claude-3-sonnet", timeout=5)
        assert spawn.args[4:] == ["--model", "claude-3-sonnet"]
        assert "-m" not in spawn.args

    async def test_effort_after_model(self, spawn):
        await invoke_claude_cli("p", "/proj", model="m", effort="high", timeout=5)
        assert spawn.args[4:] == ["--model", "m", "--effort", "high"]

    async def test_effort_without_model(self, spawn):
        await invoke_claude_cli("p", "/proj", effort="high", timeout=5)
        assert spawn.args[4:] == ["--effort", "high"]

    async def test_effort_none_omits_flag(self, spawn):
        await invoke_claude_cli("p", "/proj", model="m", timeout=5)
        assert "--effort" not in spawn.args

    async def test_persona_file_appends_content(self, spawn, tmp_path):
        persona = tmp_path / "persona.md"
        persona.write_text("You are ünicode.\nLine 2\n", encoding="utf-8")
        await invoke_claude_cli(
            "p", "/proj", model="m", effort="low", persona_file=str(persona), timeout=5
        )
        assert spawn.args[4:] == [
            "--model",
            "m",
            "--effort",
            "low",
            "--append-system-prompt",
            "You are ünicode.\nLine 2\n",
        ]

    async def test_missing_persona_raises_before_spawn(self, spawn, tmp_path):
        with pytest.raises(FileNotFoundError, match="coding-agent persona not found"):
            await invoke_claude_cli(
                "p", "/proj", persona_file=str(tmp_path / "nope.md"), timeout=5
            )
        assert spawn.calls == []

    async def test_directory_persona_raises_before_spawn(self, spawn, tmp_path):
        with pytest.raises(FileNotFoundError, match="coding-agent persona not found"):
            await invoke_claude_cli("p", "/proj", persona_file=str(tmp_path), timeout=5)
        assert spawn.calls == []

    async def test_persona_none_omits_flag(self, spawn):
        await invoke_claude_cli("p", "/proj", persona_file=None, timeout=5)
        assert "--append-system-prompt" not in spawn.args

    async def test_timeout_none_resolves_via_get_foreman_timeout(self, spawn, monkeypatch):
        seen = {}

        async def fake_comm(process, timeout):
            seen["timeout"] = timeout
            return b"", b""

        monkeypatch.setattr(tools, "_communicate_or_kill_group", fake_comm)
        monkeypatch.setattr(tools, "get_foreman_timeout", lambda: 77)
        await invoke_claude_cli("p", "/proj")
        assert seen["timeout"] == 77

    async def test_explicit_timeout_skips_get_foreman_timeout(self, spawn, monkeypatch):
        def boom():
            raise AssertionError("must not be called")

        monkeypatch.setattr(tools, "get_foreman_timeout", boom)
        await invoke_claude_cli("p", "/proj", timeout=5)

    async def test_get_foreman_timeout_error_propagates_before_spawn(self, spawn, monkeypatch):
        def bad():
            raise ValueError("missing")

        monkeypatch.setattr(tools, "get_foreman_timeout", bad)
        with pytest.raises(ValueError):
            await invoke_claude_cli("p", "/proj")
        assert spawn.calls == []


# --------------------------------------------------------------------------- env scrubbing


class TestEnvironmentScrubbing:
    async def _child_env(self, spawn) -> dict:
        await invoke_claude_cli("p", "/proj", timeout=5)
        return spawn.kwargs["env"]

    async def test_anthropic_api_key_stripped(self, spawn, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
        env = await self._child_env(spawn)
        assert "ANTHROPIC_API_KEY" not in env
        assert os.environ["ANTHROPIC_API_KEY"] == "sk-secret"

    async def test_host_project_root_stripped(self, spawn, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        env = await self._child_env(spawn)
        assert "HOST_PROJECT_ROOT" not in env
        assert os.environ["HOST_PROJECT_ROOT"] == "/host/root"

    async def test_dead_otel_vars_not_injected(self, spawn, monkeypatch):
        for v in _DEAD_OTEL_VARS:
            monkeypatch.delenv(v, raising=False)
        env = await self._child_env(spawn)
        for v in _DEAD_OTEL_VARS:
            assert v not in env

    async def test_dead_otel_vars_scrubbed_when_exported(self, spawn, monkeypatch):
        for v in _DEAD_OTEL_VARS:
            monkeypatch.setenv(v, "1")
        env = await self._child_env(spawn)
        for v in _DEAD_OTEL_VARS:
            assert v not in env
            assert os.environ[v] == "1"

    async def test_calling_session_scrub(self, spawn, monkeypatch):
        scrubbed = [
            "DELTA_SHELL_GUARD",
            "CLAUDECODE",
            "CLAUDE_PID",
            "CLAUDE_EFFORT",
            "CLAUDE_CODE_ENTRYPOINT",
            "CLAUDE_CODE_SSE_PORT",
            "CLAUDE_CODE_FOO",
        ]
        for name in scrubbed:
            monkeypatch.setenv(name, "x")
        monkeypatch.setenv("CLAUDE_API_KEY", "k")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/cfg")
        env = await self._child_env(spawn)
        for name in scrubbed:
            assert name not in env
            assert os.environ[name] == "x"
        assert env["CLAUDE_API_KEY"] == "k"
        assert env["CLAUDE_CONFIG_DIR"] == "/cfg"

    async def test_tracing_scrub(self, spawn, monkeypatch):
        monkeypatch.setenv("GOOGLE_API_KEY", "g-key")
        for v in _TRACING_VARS:
            monkeypatch.setenv(v, "t")
        env = await self._child_env(spawn)
        for v in _TRACING_VARS:
            assert v not in env
            assert os.environ[v] == "t"
        assert env["GOOGLE_API_KEY"] == "g-key"

    async def test_tracing_vars_not_injected_when_absent(self, spawn, monkeypatch):
        for v in _TRACING_VARS:
            monkeypatch.delenv(v, raising=False)
        env = await self._child_env(spawn)
        for v in _TRACING_VARS:
            assert v not in env

    async def test_foreman_session_marker_when_unset(self, spawn, monkeypatch):
        monkeypatch.delenv("DELTA_FOREMAN_SESSION", raising=False)
        env = await self._child_env(spawn)
        assert env["DELTA_FOREMAN_SESSION"] == "1"
        assert "DELTA_FOREMAN_SESSION" not in os.environ

    async def test_foreman_session_marker_overrides_exported_value(self, spawn, monkeypatch):
        monkeypatch.setenv("DELTA_FOREMAN_SESSION", "0")
        env = await self._child_env(spawn)
        assert env["DELTA_FOREMAN_SESSION"] == "1"
        assert os.environ["DELTA_FOREMAN_SESSION"] == "0"

    async def test_child_env_is_a_copy(self, spawn):
        env = await self._child_env(spawn)
        assert env is not os.environ
        assert isinstance(env, dict)
