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
    _communicate_or_kill_group,
    _is_calling_session_var,
    execute_command_in_container,
    invoke_claude_cli,
)

SPAWN = "app.core.tools.asyncio.create_subprocess_exec"


def _fake_process(returncode=0, stdout=b"", stderr=b"", pid=424242):
    process = MagicMock()
    process.pid = pid
    process.returncode = returncode
    process.communicate = AsyncMock(return_value=(stdout, stderr))
    process.wait = AsyncMock(return_value=returncode)
    return process


async def _run_cli(**kwargs):
    """Run invoke_claude_cli over a fake process; return (result, spawn mock)."""
    spawn = AsyncMock(return_value=_fake_process())
    kwargs.setdefault("prompt", "do it")
    kwargs.setdefault("project_path", "/tmp")
    kwargs.setdefault("timeout", 5)
    with patch(SPAWN, spawn):
        result = await invoke_claude_cli(**kwargs)
    return result, spawn


def _cmd(spawn):
    return list(spawn.call_args.args)


def _env(spawn):
    return spawn.call_args.kwargs["env"]


def _is_dead(pid: int, wait: float = 1.0) -> bool:
    """A grandchild counts as dead when gone or a zombie."""
    deadline = time.monotonic() + wait
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text()
            if stat_text.rsplit(")", 1)[1].split()[0] == "Z":
                return True
        except (FileNotFoundError, ProcessLookupError):
            return True
        except OSError:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)


def _hang_script(path: Path, pidfile: Path) -> Path:
    path.write_text(
        "#!/bin/sh\n"
        "sleep 30 &\n"
        f"echo $! > {pidfile}\n"
        "exec sleep 30\n"
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _read_pid(pidfile: Path) -> int:
    return int(pidfile.read_text().strip())


async def _wait_for_file(path: Path, limit: float = 3.0):
    deadline = time.monotonic() + limit
    while not (path.exists() and path.read_text().strip()):
        assert time.monotonic() < deadline, f"{path} never written"
        await asyncio.sleep(0.02)


class TestConstants:
    def test_reap_timeout_value(self):
        assert tools._REAP_TIMEOUT_SECONDS == 2

    def test_container_timeout_default(self):
        sig = inspect.signature(execute_command_in_container)
        assert sig.parameters["timeout"].default == 300

    def test_tracing_vars_value(self):
        assert tools._TRACING_VARS == (
            "TRACE_TO_LANGSMITH",
            "CC_LANGSMITH_API_KEY",
            "CC_LANGSMITH_PROJECT",
        )

    def test_foreman_session_var_value(self):
        assert tools._FOREMAN_SESSION_VAR == "DELTA_FOREMAN_SESSION"

    def test_dead_otel_vars_order(self):
        assert tools._DEAD_OTEL_VARS == (
            "CLAUDE_CODE_ENABLE_TELEMETRY",
            "OTEL_LOGS_EXPORTER",
            "OTEL_EXPORTER_OTLP_PROTOCOL",
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
            "OTEL_EXPORTER_OTLP_HEADERS",
            "OTEL_LOGS_EXPORT_INTERVAL",
            "OTEL_LOG_USER_PROMPTS",
        )

    def test_session_constants(self):
        assert tools._SHELL_GUARD_VAR == "DELTA_SHELL_GUARD"
        assert tools._CLAUDE_SESSION_VARS == ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT")
        assert tools._CLAUDE_SESSION_PREFIX == "CLAUDE_CODE_"

    @pytest.mark.parametrize(
        "name,expected",
        [
            ("DELTA_SHELL_GUARD", True),
            ("CLAUDECODE", True),
            ("CLAUDE_PID", True),
            ("CLAUDE_EFFORT", True),
            ("CLAUDE_CODE_ENTRYPOINT", True),
            ("CLAUDE_API_KEY", False),
            ("CLAUDE_CONFIG_DIR", False),
            ("CLAUDE_CODE", False),
            ("PATH", False),
        ],
    )
    def test_is_calling_session_var(self, name, expected):
        assert _is_calling_session_var(name) is expected


class TestCommunicateOrKillGroup:
    async def test_timeout_kills_group_reaps_once_and_reraises(self):
        process = _fake_process(pid=777)
        process.communicate = AsyncMock(side_effect=asyncio.TimeoutError)
        with patch("app.core.tools.os.killpg", side_effect=ProcessLookupError) as killpg:
            with pytest.raises(asyncio.TimeoutError):
                await _communicate_or_kill_group(process, timeout=1)
        killpg.assert_called_once_with(777, signal.SIGKILL)
        process.wait.assert_awaited_once()

    async def test_reap_that_never_returns_is_bounded(self):
        process = _fake_process(pid=778)
        process.communicate = AsyncMock(side_effect=asyncio.TimeoutError)

        async def never():
            await asyncio.Event().wait()

        process.wait = never
        with patch("app.core.tools._REAP_TIMEOUT_SECONDS", 0.05), patch(
            "app.core.tools.os.killpg"
        ):
            started = time.monotonic()
            with pytest.raises(asyncio.TimeoutError):
                await _communicate_or_kill_group(process, timeout=0.01)
        assert time.monotonic() - started < 1.0

    async def test_cancellation_kills_group_and_reraises_cancelled(self):
        process = _fake_process(pid=779)
        process.communicate = AsyncMock(side_effect=asyncio.CancelledError)
        with patch("app.core.tools.os.killpg") as killpg:
            with pytest.raises(asyncio.CancelledError):
                await _communicate_or_kill_group(process, timeout=1)
        killpg.assert_called_once_with(779, signal.SIGKILL)
        process.wait.assert_awaited_once()

    async def test_success_returns_output_without_killing(self):
        process = _fake_process(stdout=b"a", stderr=b"b")
        with patch("app.core.tools.os.killpg") as killpg:
            assert await _communicate_or_kill_group(process, timeout=1) == (b"a", b"b")
        killpg.assert_not_called()
        process.wait.assert_not_awaited()


class TestProcessGroupDiscipline:
    async def test_a_cli_hang_held_by_a_grandchild_is_bounded(self, tmp_path):
        pidfile = tmp_path / "pid"
        script = _hang_script(tmp_path / "fake_claude", pidfile)
        started = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await invoke_claude_cli(
                "p", str(tmp_path), claude_cli_path=str(script), timeout=0.3
            )
        assert time.monotonic() - started < 0.3 + tools._REAP_TIMEOUT_SECONDS + 0.5
        assert _is_dead(_read_pid(pidfile))

    async def test_a_container_command_hang_held_by_a_grandchild_is_bounded(
        self, tmp_path, monkeypatch
    ):
        pidfile = tmp_path / "pid"
        bindir = tmp_path / "bin"
        bindir.mkdir()
        _hang_script(bindir / "docker", pidfile)
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
        started = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await execute_command_in_container("c", "sleep 99", timeout=0.3)
        assert time.monotonic() - started < 0.3 + tools._REAP_TIMEOUT_SECONDS + 0.5
        assert _is_dead(_read_pid(pidfile))

    async def test_cancelling_the_cli_kills_its_process_group(self, tmp_path):
        pidfile = tmp_path / "pid"
        script = _hang_script(tmp_path / "fake_claude", pidfile)
        task = asyncio.create_task(
            invoke_claude_cli("p", str(tmp_path), claude_cli_path=str(script), timeout=30)
        )
        await _wait_for_file(pidfile)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _is_dead(_read_pid(pidfile))

    async def test_both_wrappers_start_the_child_in_its_own_session(self):
        spawn = AsyncMock(return_value=_fake_process())
        with patch(SPAWN, spawn):
            await execute_command_in_container("c", "true")
            assert spawn.call_args.kwargs["start_new_session"] is True
            await invoke_claude_cli("p", "/tmp", timeout=5)
            assert spawn.call_args.kwargs["start_new_session"] is True


class TestContainerCommand:
    async def test_command_without_workdir(self):
        spawn = AsyncMock(return_value=_fake_process())
        with patch(SPAWN, spawn):
            await execute_command_in_container("box", "ls -l")
        assert _cmd(spawn) == ["docker", "exec", "box", "sh", "-c", "ls -l"]
        kwargs = spawn.call_args.kwargs
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert "-t" not in _cmd(spawn)

    async def test_command_with_workdir(self):
        spawn = AsyncMock(return_value=_fake_process())
        with patch(SPAWN, spawn):
            await execute_command_in_container("box", "ls", workdir="/app")
        assert _cmd(spawn) == ["docker", "exec", "-w", "/app", "box", "sh", "-c", "ls"]

    async def test_empty_workdir_passes_through(self):
        spawn = AsyncMock(return_value=_fake_process())
        with patch(SPAWN, spawn):
            await execute_command_in_container("box", "ls", workdir="")
        assert _cmd(spawn) == ["docker", "exec", "-w", "", "box", "sh", "-c", "ls"]

    async def test_returns_exit_code_and_decoded_streams(self):
        spawn = AsyncMock(return_value=_fake_process(3, b"out", b"err"))
        with patch(SPAWN, spawn):
            assert await execute_command_in_container("box", "x") == (3, "out", "err")

    async def test_timeout_is_forwarded(self):
        spawn = AsyncMock(return_value=_fake_process())
        with patch(SPAWN, spawn), patch(
            "app.core.tools._communicate_or_kill_group",
            AsyncMock(return_value=(b"", b"")),
        ) as comm:
            await execute_command_in_container("box", "x", timeout=7)
        assert comm.call_args.kwargs["timeout"] == 7

    async def test_strict_utf8_decoding(self):
        spawn = AsyncMock(return_value=_fake_process(0, b"\xff\xfe", b""))
        with patch(SPAWN, spawn):
            with pytest.raises(UnicodeDecodeError):
                await execute_command_in_container("box", "x")


class TestClaudeCliArgs:
    async def test_base_args_and_spawn_kwargs(self):
        _, spawn = await _run_cli(prompt="hello", project_path="/proj")
        cmd = _cmd(spawn)
        assert cmd[:4] == ["claude", "-p", "hello", "--dangerously-skip-permissions"]
        assert "--model" not in cmd
        assert "--effort" not in cmd
        assert "--append-system-prompt" not in cmd
        kwargs = spawn.call_args.kwargs
        assert kwargs["cwd"] == "/proj"
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE

    async def test_custom_cli_path_and_long_form_model(self):
        _, spawn = await _run_cli(claude_cli_path="/bin/mine", model="opus")
        cmd = _cmd(spawn)
        assert cmd[0] == "/bin/mine"
        assert cmd[4:6] == ["--model", "opus"]
        assert not any(a in ("-m", "-m=opus", "--model=opus") for a in cmd)

    async def test_effort_follows_model_pair(self):
        _, spawn = await _run_cli(model="opus", effort="high")
        assert _cmd(spawn)[4:8] == ["--model", "opus", "--effort", "high"]

    async def test_effort_none_omits_flag(self):
        _, spawn = await _run_cli(model="opus", effort=None)
        assert "--effort" not in _cmd(spawn)

    async def test_timeout_none_resolves_via_foreman_timeout(self):
        spawn = AsyncMock(return_value=_fake_process())
        with patch(SPAWN, spawn), patch(
            "app.core.tools.get_foreman_timeout", return_value=123
        ) as gft, patch(
            "app.core.tools._communicate_or_kill_group",
            AsyncMock(return_value=(b"", b"")),
        ) as comm:
            await invoke_claude_cli("p", "/tmp")
        gft.assert_called_once_with()
        assert comm.call_args.kwargs["timeout"] == 123

    async def test_explicit_timeout_skips_foreman_timeout(self):
        spawn = AsyncMock(return_value=_fake_process())
        with patch(SPAWN, spawn), patch("app.core.tools.get_foreman_timeout") as gft:
            await invoke_claude_cli("p", "/tmp", timeout=9)
        gft.assert_not_called()


class TestPersona:
    async def test_persona_file_appends_content(self, tmp_path):
        persona = tmp_path / "persona.md"
        persona.write_text("You are an agent. ünï\n", encoding="utf-8")
        _, spawn = await _run_cli(model="opus", effort="high", persona_file=str(persona))
        cmd = _cmd(spawn)
        assert cmd[-2:] == ["--append-system-prompt", "You are an agent. ünï\n"]
        assert cmd.index("--append-system-prompt") > cmd.index("--effort")

    async def test_missing_persona_raises_before_spawn(self, tmp_path):
        spawn = AsyncMock(return_value=_fake_process())
        missing = str(tmp_path / "nope.md")
        with patch(SPAWN, spawn):
            with pytest.raises(FileNotFoundError) as exc:
                await invoke_claude_cli("p", "/tmp", timeout=5, persona_file=missing)
        assert str(exc.value) == f"coding-agent persona not found: {missing}"
        spawn.assert_not_called()

    async def test_directory_persona_raises_before_spawn(self, tmp_path):
        spawn = AsyncMock(return_value=_fake_process())
        with patch(SPAWN, spawn):
            with pytest.raises(FileNotFoundError):
                await invoke_claude_cli("p", "/tmp", timeout=5, persona_file=str(tmp_path))
        spawn.assert_not_called()

    async def test_persona_none_omits_flag(self):
        _, spawn = await _run_cli(persona_file=None)
        assert "--append-system-prompt" not in _cmd(spawn)


class TestEnvironment:
    async def test_anthropic_api_key_stripped(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
        _, spawn = await _run_cli()
        assert "ANTHROPIC_API_KEY" not in _env(spawn)
        assert os.environ["ANTHROPIC_API_KEY"] == "sk-secret"

    async def test_host_project_root_stripped_but_os_environ_untouched(self, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        _, spawn = await _run_cli()
        assert "HOST_PROJECT_ROOT" not in _env(spawn)
        assert os.environ["HOST_PROJECT_ROOT"] == "/host/root"

    @pytest.mark.parametrize("dead_var", tools._DEAD_OTEL_VARS)
    async def test_dead_otel_var_not_injected(self, dead_var, monkeypatch):
        monkeypatch.delenv(dead_var, raising=False)
        _, spawn = await _run_cli()
        assert dead_var not in _env(spawn)

    @pytest.mark.parametrize("dead_var", tools._DEAD_OTEL_VARS)
    async def test_dead_otel_var_scrubbed_when_exported(self, dead_var, monkeypatch):
        monkeypatch.setenv(dead_var, "1")
        _, spawn = await _run_cli()
        assert dead_var not in _env(spawn)
        assert os.environ[dead_var] == "1"

    async def test_calling_session_vars_scrubbed(self, monkeypatch):
        scrubbed = {
            "DELTA_SHELL_GUARD": "on",
            "CLAUDECODE": "1",
            "CLAUDE_PID": "42",
            "CLAUDE_EFFORT": "high",
            "CLAUDE_CODE_ENTRYPOINT": "cli",
            "CLAUDE_CODE_SSE_PORT": "1234",
            "CLAUDE_CODE_SESSION": "abc",
        }
        kept = {"CLAUDE_API_KEY": "k", "CLAUDE_CONFIG_DIR": "/cfg"}
        for name, value in {**scrubbed, **kept}.items():
            monkeypatch.setenv(name, value)
        before = dict(os.environ)
        _, spawn = await _run_cli()
        env = _env(spawn)
        for name in scrubbed:
            assert name not in env, name
        for name, value in kept.items():
            assert env[name] == value
        assert dict(os.environ) == before

    async def test_tracing_vars_scrubbed_and_others_pass_through(self, monkeypatch):
        monkeypatch.setenv("GOOGLE_API_KEY", "g-key")
        for name in tools._TRACING_VARS:
            monkeypatch.setenv(name, "x")
        before = dict(os.environ)
        _, spawn = await _run_cli()
        env = _env(spawn)
        for name in tools._TRACING_VARS:
            assert name not in env
        assert env["GOOGLE_API_KEY"] == "g-key"
        assert dict(os.environ) == before

    async def test_tracing_vars_not_injected(self, monkeypatch):
        for name in tools._TRACING_VARS:
            monkeypatch.delenv(name, raising=False)
        _, spawn = await _run_cli()
        for name in tools._TRACING_VARS:
            assert name not in _env(spawn)

    async def test_foreman_session_marker_set_when_unset(self, monkeypatch):
        monkeypatch.delenv("DELTA_FOREMAN_SESSION", raising=False)
        _, spawn = await _run_cli()
        assert _env(spawn)["DELTA_FOREMAN_SESSION"] == "1"
        assert "DELTA_FOREMAN_SESSION" not in os.environ

    async def test_foreman_session_marker_overrides_prior_value(self, monkeypatch):
        monkeypatch.setenv("DELTA_FOREMAN_SESSION", "0")
        _, spawn = await _run_cli()
        assert _env(spawn)["DELTA_FOREMAN_SESSION"] == "1"
        assert os.environ["DELTA_FOREMAN_SESSION"] == "0"

    async def test_env_is_a_copy_not_os_environ(self):
        _, spawn = await _run_cli()
        assert _env(spawn) is not os.environ


class TestReturnValue:
    async def test_exit_code_and_streams_preserved(self):
        spawn = AsyncMock(return_value=_fake_process(1, b"o", b"e"))
        with patch(SPAWN, spawn):
            result = await invoke_claude_cli("p", "/tmp", timeout=5)
        assert result == (1, "o", "e")

    async def test_strict_utf8_decoding(self):
        spawn = AsyncMock(return_value=_fake_process(0, b"ok", b"\xff"))
        with patch(SPAWN, spawn):
            with pytest.raises(UnicodeDecodeError):
                await invoke_claude_cli("p", "/tmp", timeout=5)

    async def test_real_subprocess_nonzero_exit(self, tmp_path):
        script = tmp_path / "fake_claude"
        script.write_text("#!/bin/sh\necho o\necho e >&2\nexit 1\n")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        result = await invoke_claude_cli(
            "p", str(tmp_path), claude_cli_path=str(script), timeout=5
        )
        assert result == (1, "o\n", "e\n")
