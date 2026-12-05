import asyncio
import inspect
import os
import signal
import stat
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import tools
from app.core.tools import (
    _CLAUDE_SESSION_PREFIX,
    _CLAUDE_SESSION_VARS,
    _DEAD_OTEL_VARS,
    _FOREMAN_SESSION_VAR,
    _SHELL_GUARD_VAR,
    _TRACING_VARS,
    _communicate_or_kill_group,
    _is_calling_session_var,
    execute_command_in_container,
    invoke_claude_cli,
)

SPAWN = "app.core.tools.asyncio.create_subprocess_exec"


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


def spawn_mock(process=None):
    return AsyncMock(return_value=process or FakeProcess())


async def run_cli(env_patch=None, **kwargs):
    """Run invoke_claude_cli over a fake process; return the spawn mock."""
    mock = spawn_mock()
    with patch(SPAWN, mock):
        await invoke_claude_cli("hello", "/proj", timeout=5, **kwargs)
    return mock


def child_env(mock):
    return mock.call_args.kwargs["env"]


# --------------------------------------------------------------------------
# execute_command_in_container
# --------------------------------------------------------------------------


class TestExecuteCommandInContainer:
    def test_timeout_default_is_300(self):
        sig = inspect.signature(execute_command_in_container)
        assert sig.parameters["timeout"].default == 300

    async def test_argv_without_workdir(self):
        mock = spawn_mock()
        with patch(SPAWN, mock):
            await execute_command_in_container("box", "ls -l")
        assert list(mock.call_args.args) == ["docker", "exec", "box", "sh", "-c", "ls -l"]

    async def test_argv_with_workdir(self):
        mock = spawn_mock()
        with patch(SPAWN, mock):
            await execute_command_in_container("box", "ls", workdir="/app")
        assert list(mock.call_args.args) == [
            "docker", "exec", "-w", "/app", "box", "sh", "-c", "ls",
        ]

    async def test_empty_workdir_is_preserved(self):
        mock = spawn_mock()
        with patch(SPAWN, mock):
            await execute_command_in_container("box", "ls", workdir="")
        assert list(mock.call_args.args) == [
            "docker", "exec", "-w", "", "box", "sh", "-c", "ls",
        ]

    async def test_no_tty_flag(self):
        mock = spawn_mock()
        with patch(SPAWN, mock):
            await execute_command_in_container("box", "ls", workdir="/app")
        assert "-t" not in mock.call_args.args

    async def test_spawn_kwargs(self):
        mock = spawn_mock()
        with patch(SPAWN, mock):
            await execute_command_in_container("box", "ls")
        kwargs = mock.call_args.kwargs
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert kwargs["start_new_session"] is True

    async def test_timeout_passed_as_keyword(self):
        comm = AsyncMock(return_value=(b"", b""))
        with patch(SPAWN, spawn_mock()), patch.object(tools, "_communicate_or_kill_group", comm):
            await execute_command_in_container("box", "x", timeout=7)
        assert comm.call_args.kwargs["timeout"] == 7

    async def test_returns_exact_exit_code_and_text(self):
        proc = FakeProcess(returncode=3, stdout=b"out", stderr=b"err")
        with patch(SPAWN, spawn_mock(proc)):
            result = await execute_command_in_container("box", "x")
        assert result == (3, "out", "err")

    @pytest.mark.parametrize(
        "stdout,stderr", [(b"ok", b"\xff"), (b"\xff\xfe", b"")]
    )
    async def test_strict_utf8_decoding(self, stdout, stderr):
        proc = FakeProcess(stdout=stdout, stderr=stderr)
        with patch(SPAWN, spawn_mock(proc)):
            with pytest.raises(UnicodeDecodeError):
                await execute_command_in_container("box", "x")


# --------------------------------------------------------------------------
# invoke_claude_cli
# --------------------------------------------------------------------------


class TestInvokeClaudeCli:
    async def test_base_args(self):
        mock = await run_cli(claude_cli_path="/bin/claude-x")
        assert list(mock.call_args.args) == [
            "/bin/claude-x", "-p", "hello", "--dangerously-skip-permissions",
        ]
        assert "--model" not in mock.call_args.args
        assert "--effort" not in mock.call_args.args
        assert "--append-system-prompt" not in mock.call_args.args

    async def test_model_long_form(self):
        mock = await run_cli(model="claude-3-5-sonnet")
        args = list(mock.call_args.args)
        assert args[:4] == ["claude", "-p", "hello", "--dangerously-skip-permissions"]
        assert args[4:6] == ["--model", "claude-3-5-sonnet"]
        assert "-m" not in args

    async def test_empty_model_is_preserved(self):
        mock = await run_cli(model="")
        assert list(mock.call_args.args)[4:6] == ["--model", ""]

    async def test_effort_follows_model(self):
        mock = await run_cli(model="m", effort="high")
        assert list(mock.call_args.args)[4:8] == ["--model", "m", "--effort", "high"]

    async def test_effort_none_omitted(self):
        mock = await run_cli(model="m", effort=None)
        assert "--effort" not in mock.call_args.args

    async def test_spawn_kwargs(self):
        mock = await run_cli()
        kwargs = mock.call_args.kwargs
        assert kwargs["cwd"] == "/proj"
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert kwargs["start_new_session"] is True

    async def test_persona_file_appends_content(self, tmp_path):
        persona = tmp_path / "persona.md"
        persona.write_text("You are an agent. \N{EM DASH} ok", encoding="utf-8")
        mock = await run_cli(model="m", effort="high", persona_file=str(persona))
        assert list(mock.call_args.args)[4:] == [
            "--model", "m",
            "--effort", "high",
            "--append-system-prompt", "You are an agent. \N{EM DASH} ok",
        ]

    async def test_missing_persona_raises_before_spawn(self, tmp_path):
        mock = spawn_mock()
        with patch(SPAWN, mock):
            with pytest.raises(FileNotFoundError, match="coding-agent persona not found"):
                await invoke_claude_cli(
                    "p", "/proj", timeout=5, persona_file=str(tmp_path / "nope.md")
                )
        mock.assert_not_called()

    async def test_directory_persona_raises_before_spawn(self, tmp_path):
        mock = spawn_mock()
        with patch(SPAWN, mock):
            with pytest.raises(FileNotFoundError):
                await invoke_claude_cli("p", "/proj", timeout=5, persona_file=str(tmp_path))
        mock.assert_not_called()

    async def test_persona_none_omits_flag(self):
        mock = await run_cli(persona_file=None)
        assert "--append-system-prompt" not in mock.call_args.args

    async def test_return_code_fidelity(self):
        proc = FakeProcess(returncode=1, stdout=b"o", stderr=b"e")
        with patch(SPAWN, spawn_mock(proc)):
            result = await invoke_claude_cli("p", "/proj", timeout=5)
        assert result == (1, "o", "e")

    async def test_timeout_none_resolves_via_foreman_timeout(self):
        comm = AsyncMock(return_value=(b"", b""))
        with (
            patch(SPAWN, spawn_mock()),
            patch.object(tools, "_communicate_or_kill_group", comm),
            patch("app.core.tools.get_foreman_timeout", return_value=42) as gft,
        ):
            await invoke_claude_cli("p", "/proj")
        gft.assert_called_once_with()
        assert comm.call_args.kwargs["timeout"] == 42

    async def test_explicit_timeout_skips_foreman_lookup(self):
        comm = AsyncMock(return_value=(b"", b""))
        with (
            patch(SPAWN, spawn_mock()),
            patch.object(tools, "_communicate_or_kill_group", comm),
            patch("app.core.tools.get_foreman_timeout", side_effect=AssertionError) as gft,
        ):
            await invoke_claude_cli("p", "/proj", timeout=9)
        gft.assert_not_called()
        assert comm.call_args.kwargs["timeout"] == 9

    @pytest.mark.parametrize(
        "stdout,stderr", [(b"ok", b"\xff"), (b"\xff\xfe", b"")]
    )
    async def test_strict_utf8_decoding(self, stdout, stderr):
        proc = FakeProcess(stdout=stdout, stderr=stderr)
        with patch(SPAWN, spawn_mock(proc)):
            with pytest.raises(UnicodeDecodeError):
                await invoke_claude_cli("p", "/proj", timeout=5)


# --------------------------------------------------------------------------
# Environment scrubbing
# --------------------------------------------------------------------------


class TestEnvironmentScrubbing:
    async def test_anthropic_api_key_stripped(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
        mock = await run_cli()
        assert "ANTHROPIC_API_KEY" not in child_env(mock)
        assert os.environ["ANTHROPIC_API_KEY"] == "sk-secret"

    async def test_host_project_root_stripped(self, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        mock = await run_cli()
        assert "HOST_PROJECT_ROOT" not in child_env(mock)
        assert os.environ["HOST_PROJECT_ROOT"] == "/host/root"

    def test_dead_otel_vars_by_value(self):
        assert _DEAD_OTEL_VARS == (
            "CLAUDE_CODE_ENABLE_TELEMETRY",
            "OTEL_LOGS_EXPORTER",
            "OTEL_EXPORTER_OTLP_PROTOCOL",
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
            "OTEL_EXPORTER_OTLP_HEADERS",
            "OTEL_LOGS_EXPORT_INTERVAL",
            "OTEL_LOG_USER_PROMPTS",
        )

    async def test_dead_otel_vars_not_injected(self, monkeypatch):
        for name in _DEAD_OTEL_VARS:
            monkeypatch.delenv(name, raising=False)
        mock = await run_cli()
        for name in _DEAD_OTEL_VARS:
            assert name not in child_env(mock)

    async def test_dead_otel_vars_scrubbed_when_exported(self, monkeypatch):
        for name in _DEAD_OTEL_VARS:
            monkeypatch.setenv(name, "1")
        mock = await run_cli()
        for name in _DEAD_OTEL_VARS:
            assert name not in child_env(mock)
            assert os.environ[name] == "1"

    async def test_calling_session_vars_scrubbed(self, monkeypatch):
        stripped = [
            "DELTA_SHELL_GUARD",
            "CLAUDECODE",
            "CLAUDE_PID",
            "CLAUDE_EFFORT",
            "CLAUDE_CODE_ENTRYPOINT",
            "CLAUDE_CODE_SSE_PORT",
            "CLAUDE_CODE_FOO",
        ]
        kept = {"CLAUDE_API_KEY": "k", "CLAUDE_CONFIG_DIR": "/cfg"}
        for name in stripped:
            monkeypatch.setenv(name, "x")
        for name, value in kept.items():
            monkeypatch.setenv(name, value)
        mock = await run_cli()
        env = child_env(mock)
        for name in stripped:
            assert name not in env
            assert os.environ[name] == "x"
        for name, value in kept.items():
            assert env[name] == value
            assert os.environ[name] == value

    def test_is_calling_session_var(self):
        assert _SHELL_GUARD_VAR == "DELTA_SHELL_GUARD"
        assert _CLAUDE_SESSION_VARS == ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT")
        assert _CLAUDE_SESSION_PREFIX == "CLAUDE_CODE_"
        assert _is_calling_session_var("DELTA_SHELL_GUARD")
        assert _is_calling_session_var("CLAUDECODE")
        assert _is_calling_session_var("CLAUDE_CODE_X")
        assert not _is_calling_session_var("CLAUDE_API_KEY")
        assert not _is_calling_session_var("CLAUDE_CONFIG_DIR")
        assert not _is_calling_session_var("CLAUDE_CODEX")

    def test_tracing_vars_by_value(self):
        assert _TRACING_VARS == (
            "TRACE_TO_LANGSMITH",
            "CC_LANGSMITH_API_KEY",
            "CC_LANGSMITH_PROJECT",
        )

    async def test_tracing_vars_scrubbed(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_API_KEY", "g-key")
        for name in _TRACING_VARS:
            monkeypatch.setenv(name, "t")
        mock = await run_cli()
        env = child_env(mock)
        for name in _TRACING_VARS:
            assert name not in env
            assert os.environ[name] == "t"
        assert env["GOOGLE_API_KEY"] == "g-key"
        assert os.environ["GOOGLE_API_KEY"] == "g-key"

    def test_foreman_session_var_by_value(self):
        assert _FOREMAN_SESSION_VAR == "DELTA_FOREMAN_SESSION"

    async def test_foreman_session_set_when_unset(self, monkeypatch):
        monkeypatch.delenv(_FOREMAN_SESSION_VAR, raising=False)
        mock = await run_cli()
        assert child_env(mock)[_FOREMAN_SESSION_VAR] == "1"
        assert _FOREMAN_SESSION_VAR not in os.environ

    async def test_foreman_session_overrides_exported_zero(self, monkeypatch):
        monkeypatch.setenv(_FOREMAN_SESSION_VAR, "0")
        mock = await run_cli()
        assert child_env(mock)[_FOREMAN_SESSION_VAR] == "1"
        assert os.environ[_FOREMAN_SESSION_VAR] == "0"

    async def test_unlisted_vars_pass_through(self, monkeypatch):
        monkeypatch.setenv("SOME_OTHER_VAR", "keep")
        mock = await run_cli()
        assert child_env(mock)["SOME_OTHER_VAR"] == "keep"


# --------------------------------------------------------------------------
# Process-group discipline
# --------------------------------------------------------------------------

HANG_SCRIPT = """#!/bin/sh
echo $$ > "{dir}/parent.pid"
sleep 60 &
echo $! > "{dir}/child.pid"
wait
"""


def _make_hang_script(directory: Path, name: str) -> Path:
    script = directory / name
    script.write_text(HANG_SCRIPT.format(dir=directory))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def _is_dead(pid: int) -> bool:
    """A missing process or a zombie both count as dead."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return True
    except OSError:
        return True
    return state in ("Z", "X")


async def _wait_for_file(path: Path, limit: float = 5.0) -> int:
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return int(path.read_text().strip())
        await asyncio.sleep(0.02)
    raise AssertionError(f"{path} never appeared")


async def _assert_dies(pid: int, limit: float = 5.0) -> None:
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if _is_dead(pid):
            return
        await asyncio.sleep(0.05)
    os.kill(pid, signal.SIGKILL)
    raise AssertionError(f"process {pid} survived")


class TestProcessGroupDiscipline:
    def test_reap_timeout_by_value(self):
        assert tools._REAP_TIMEOUT_SECONDS == 2

    async def test_a_cli_hang_held_by_a_grandchild_is_bounded(self, tmp_path):
        script = _make_hang_script(tmp_path, "fake_claude")
        started = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await invoke_claude_cli(
                "p", str(tmp_path), claude_cli_path=str(script), timeout=1
            )
        assert time.monotonic() - started < 8
        await _assert_dies(await _wait_for_file(tmp_path / "child.pid"))
        await _assert_dies(await _wait_for_file(tmp_path / "parent.pid"))

    async def test_a_container_command_hang_held_by_a_grandchild_is_bounded(
        self, tmp_path, monkeypatch
    ):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        _make_hang_script(bindir, "docker")
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
        started = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await execute_command_in_container("box", "x", timeout=1)
        assert time.monotonic() - started < 8
        await _assert_dies(await _wait_for_file(bindir / "child.pid"))
        await _assert_dies(await _wait_for_file(bindir / "parent.pid"))

    async def test_cancelling_the_cli_kills_its_process_group(self, tmp_path):
        script = _make_hang_script(tmp_path, "fake_claude")
        task = asyncio.create_task(
            invoke_claude_cli(
                "p", str(tmp_path), claude_cli_path=str(script), timeout=60
            )
        )
        child = await _wait_for_file(tmp_path / "child.pid")
        parent = await _wait_for_file(tmp_path / "parent.pid")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _assert_dies(child)
        await _assert_dies(parent)

    async def test_both_wrappers_start_the_child_in_its_own_session(self):
        mock = spawn_mock()
        with patch(SPAWN, mock):
            await execute_command_in_container("box", "x")
            await invoke_claude_cli("p", "/proj", timeout=5)
        assert mock.call_count == 2
        for call in mock.call_args_list:
            assert call.kwargs["start_new_session"] is True

    async def test_timeout_kills_group_and_reaps_once(self):
        proc = MagicMock()
        proc.pid = 31337
        proc.wait = AsyncMock(return_value=0)

        async def hang():
            await asyncio.sleep(3600)

        proc.communicate = hang
        with patch.object(tools.os, "killpg", side_effect=ProcessLookupError) as killpg:
            with pytest.raises(asyncio.TimeoutError):
                await _communicate_or_kill_group(proc, timeout=0.05)
        killpg.assert_called_once_with(31337, signal.SIGKILL)
        proc.wait.assert_awaited_once()

    async def test_cancellation_kills_group_and_reraises(self):
        proc = MagicMock()
        proc.pid = 31338
        proc.wait = AsyncMock(return_value=0)

        async def hang():
            await asyncio.sleep(3600)

        proc.communicate = hang
        with patch.object(tools.os, "killpg") as killpg:
            task = asyncio.create_task(_communicate_or_kill_group(proc, timeout=60))
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        killpg.assert_called_once_with(31338, signal.SIGKILL)
        proc.wait.assert_awaited_once()

    async def test_hanging_reap_is_bounded(self, monkeypatch):
        monkeypatch.setattr(tools, "_REAP_TIMEOUT_SECONDS", 0.05)
        proc = MagicMock()
        proc.pid = 31339

        async def hang():
            await asyncio.sleep(3600)

        proc.communicate = hang
        proc.wait = hang
        with patch.object(tools.os, "killpg"):
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(
                    _communicate_or_kill_group(proc, timeout=0.05), timeout=3
                )

    async def test_success_returns_raw_bytes_without_kill(self):
        proc = FakeProcess(stdout=b"a", stderr=b"b")
        with patch.object(tools.os, "killpg") as killpg:
            assert await _communicate_or_kill_group(proc, timeout=5) == (b"a", b"b")
        killpg.assert_not_called()
