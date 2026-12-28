"""Tests for app.core.tools: bounded subprocess execution and environment scrubbing."""
import asyncio
import inspect
import os
import signal
import stat
import subprocess
import time
from pathlib import Path
from unittest import mock

import pytest

import app.core
from app.core import tools
from app.core.tools import (
    _coder_tmpdir,
    _communicate_or_kill_group,
    _is_calling_session_var,
    execute_command_in_container,
    invoke_claude_cli,
)


class FakeProcess:
    def __init__(self, stdout=b"", stderr=b"", returncode=0, pid=424242):
        self._out = (stdout, stderr)
        self.returncode = returncode
        self.pid = pid

    async def communicate(self):
        return self._out

    async def wait(self):
        return self.returncode


def _spawn_mock(process=None):
    return mock.AsyncMock(return_value=process or FakeProcess())


@pytest.fixture(autouse=True)
def _tmpdir_root(tmp_path, monkeypatch):
    """Keep per-project TMPDIR directories out of the real /tmp."""
    root = tmp_path / "tmproot"
    root.mkdir()
    monkeypatch.setattr(tools, "_CODER_TMPDIR_ROOT", str(root))
    return root


@pytest.fixture
def project(tmp_path):
    p = tmp_path / "proj"
    p.mkdir()
    return p


async def _run_cli(project, **kwargs):
    """Run invoke_claude_cli against a fake process; return (result, spawn mock)."""
    spawn = _spawn_mock()
    with mock.patch.object(tools.asyncio, "create_subprocess_exec", spawn):
        result = await invoke_claude_cli("hi", str(project), timeout=5, **kwargs)
    return result, spawn


def _child_env(spawn):
    return spawn.call_args.kwargs["env"]


def _argv(spawn):
    return list(spawn.call_args.args)


# ---------------------------------------------------------------- real processes


def _write_script(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _is_dead(pid: int) -> bool:
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        text = None
    if text is not None:
        return text.rsplit(")", 1)[1].split()[0] == "Z"
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


async def _wait_dead(pid: int, limit: float = 3.0) -> bool:
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if _is_dead(pid):
            return True
        await asyncio.sleep(0.05)
    return _is_dead(pid)


async def _read_pid(pidfile: Path, limit: float = 5.0) -> int:
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if pidfile.exists() and pidfile.read_text().strip():
            return int(pidfile.read_text().strip())
        await asyncio.sleep(0.02)
    raise AssertionError("grandchild pid never written")


_HANGING_SCRIPT = 'sleep 60 &\necho $! > "$PIDFILE"\nwait\n'


class TestProcessGroupDiscipline:
    async def test_a_cli_hang_held_by_a_grandchild_is_bounded(self, tmp_path, project, monkeypatch):
        pidfile = tmp_path / "pid"
        monkeypatch.setenv("PIDFILE", str(pidfile))
        script = _write_script(tmp_path / "fakeclaude", _HANGING_SCRIPT)
        start = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await invoke_claude_cli("hi", str(project), claude_cli_path=str(script), timeout=0.3)
        assert time.monotonic() - start < 0.3 + tools._REAP_TIMEOUT_SECONDS + 1
        assert await _wait_dead(await _read_pid(pidfile))

    async def test_a_container_command_hang_held_by_a_grandchild_is_bounded(
        self, tmp_path, monkeypatch
    ):
        pidfile = tmp_path / "pid"
        monkeypatch.setenv("PIDFILE", str(pidfile))
        bindir = tmp_path / "bin"
        bindir.mkdir()
        _write_script(bindir / "docker", _HANGING_SCRIPT)
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
        start = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await execute_command_in_container("box", "x", timeout=0.3)
        assert time.monotonic() - start < 0.3 + tools._REAP_TIMEOUT_SECONDS + 1
        assert await _wait_dead(await _read_pid(pidfile))

    async def test_cancelling_the_cli_kills_its_process_group(self, tmp_path, project, monkeypatch):
        pidfile = tmp_path / "pid"
        monkeypatch.setenv("PIDFILE", str(pidfile))
        script = _write_script(tmp_path / "fakeclaude", _HANGING_SCRIPT)
        task = asyncio.create_task(
            invoke_claude_cli("hi", str(project), claude_cli_path=str(script), timeout=30)
        )
        pid = await _read_pid(pidfile)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await _wait_dead(pid)

    async def test_both_wrappers_start_the_child_in_its_own_session(self, project):
        with mock.patch.object(tools.asyncio, "create_subprocess_exec", _spawn_mock()) as spawn:
            await execute_command_in_container("box", "x", timeout=5)
            await invoke_claude_cli("hi", str(project), timeout=5)
        assert spawn.call_count == 2
        for call in spawn.call_args_list:
            assert call.kwargs["start_new_session"] is True
            assert call.kwargs["stdin"] == asyncio.subprocess.DEVNULL

    async def test_timeout_kills_group_and_reaps_once(self):
        process = mock.Mock()
        process.pid = 4321
        process.communicate = mock.AsyncMock(side_effect=asyncio.TimeoutError)
        process.wait = mock.AsyncMock(return_value=-9)
        with mock.patch.object(tools.os, "killpg", side_effect=ProcessLookupError) as killpg:
            with pytest.raises(asyncio.TimeoutError):
                await _communicate_or_kill_group(process, timeout=1)
        killpg.assert_called_once_with(4321, signal.SIGKILL)
        process.wait.assert_awaited_once()

    async def test_hung_reap_is_bounded(self, monkeypatch):
        monkeypatch.setattr(tools, "_REAP_TIMEOUT_SECONDS", 0.05)

        async def never():
            await asyncio.Event().wait()

        process = mock.Mock()
        process.pid = 4321
        process.communicate = mock.AsyncMock(side_effect=asyncio.TimeoutError)
        process.wait = never
        start = time.monotonic()
        with mock.patch.object(tools.os, "killpg"):
            with pytest.raises(asyncio.TimeoutError):
                await _communicate_or_kill_group(process, timeout=1)
        assert time.monotonic() - start < 1

    async def test_cancellation_is_reraised_after_kill(self):
        process = mock.Mock()
        process.pid = 4321
        process.communicate = mock.AsyncMock(side_effect=asyncio.CancelledError)
        process.wait = mock.AsyncMock(return_value=-9)
        with mock.patch.object(tools.os, "killpg") as killpg:
            with pytest.raises(asyncio.CancelledError):
                await _communicate_or_kill_group(process, timeout=1)
        killpg.assert_called_once_with(4321, signal.SIGKILL)

    async def test_success_does_not_kill(self):
        with mock.patch.object(tools.os, "killpg") as killpg:
            result = await _communicate_or_kill_group(FakeProcess(b"a", b"b"), timeout=1)
        assert result == (b"a", b"b")
        killpg.assert_not_called()


class TestConstantsAndParameters:
    def test_reap_timeout_is_two(self):
        assert tools._REAP_TIMEOUT_SECONDS == 2

    def test_container_timeout_default_is_300(self):
        assert inspect.signature(execute_command_in_container).parameters["timeout"].default == 300

    async def test_container_passes_timeout_by_keyword(self):
        with mock.patch.object(tools.asyncio, "create_subprocess_exec", _spawn_mock()):
            with mock.patch.object(
                tools, "_communicate_or_kill_group", mock.AsyncMock(return_value=(b"", b""))
            ) as comm:
                await execute_command_in_container("box", "x", timeout=7)
        assert comm.call_args.kwargs["timeout"] == 7

    async def test_cli_passes_timeout_by_keyword(self, project):
        with mock.patch.object(tools.asyncio, "create_subprocess_exec", _spawn_mock()):
            with mock.patch.object(
                tools, "_communicate_or_kill_group", mock.AsyncMock(return_value=(b"", b""))
            ) as comm:
                await invoke_claude_cli("hi", str(project), timeout=9)
        assert comm.call_args.kwargs["timeout"] == 9

    def test_exported_from_package(self):
        assert app.core.execute_command_in_container is execute_command_in_container
        assert app.core.invoke_claude_cli is invoke_claude_cli


class TestStrictDecoding:
    @pytest.mark.parametrize("out,err", [(b"ok", b"\xff"), (b"\xff\xfe", b"")])
    async def test_cli_raises_on_invalid_utf8(self, project, out, err):
        spawn = _spawn_mock(FakeProcess(out, err))
        with mock.patch.object(tools.asyncio, "create_subprocess_exec", spawn):
            with pytest.raises(UnicodeDecodeError):
                await invoke_claude_cli("hi", str(project), timeout=5)

    @pytest.mark.parametrize("out,err", [(b"ok", b"\xff"), (b"\xff\xfe", b"")])
    async def test_container_raises_on_invalid_utf8(self, out, err):
        spawn = _spawn_mock(FakeProcess(out, err))
        with mock.patch.object(tools.asyncio, "create_subprocess_exec", spawn):
            with pytest.raises(UnicodeDecodeError):
                await execute_command_in_container("box", "x", timeout=5)


class TestExitCodeAndOutput:
    async def test_cli_preserves_exit_code_and_streams(self, project):
        spawn = _spawn_mock(FakeProcess(b"o", b"e", returncode=1))
        with mock.patch.object(tools.asyncio, "create_subprocess_exec", spawn):
            result = await invoke_claude_cli("hi", str(project), timeout=5)
        assert result == (1, "o", "e")

    async def test_container_preserves_exit_code_and_streams(self):
        spawn = _spawn_mock(FakeProcess(b"o", b"e", returncode=3))
        with mock.patch.object(tools.asyncio, "create_subprocess_exec", spawn):
            result = await execute_command_in_container("box", "x", timeout=5)
        assert result == (3, "o", "e")


class TestCliArguments:
    async def test_mandatory_skip_permissions_at_position_4(self, project):
        _, spawn = await _run_cli(project)
        argv = _argv(spawn)
        assert argv[:4] == ["claude", "-p", "hi", "--dangerously-skip-permissions"]
        assert "--model" not in argv
        assert "--effort" not in argv
        assert "--append-system-prompt" not in argv
        assert spawn.call_args.kwargs["cwd"] == str(project)

    async def test_custom_cli_path(self, project):
        spawn = _spawn_mock()
        with mock.patch.object(tools.asyncio, "create_subprocess_exec", spawn):
            await invoke_claude_cli("hi", str(project), claude_cli_path="/x/claude", timeout=5)
        assert _argv(spawn)[0] == "/x/claude"

    async def test_model_long_form(self, project):
        _, spawn = await _run_cli(project, model="sonnet")
        argv = _argv(spawn)
        assert argv[4:6] == ["--model", "sonnet"]
        assert "-m" not in argv
        assert not any(a.startswith("--model=") for a in argv)

    async def test_empty_model_preserved(self, project):
        _, spawn = await _run_cli(project, model="")
        assert _argv(spawn)[4:6] == ["--model", ""]

    async def test_effort_follows_model_pair(self, project):
        _, spawn = await _run_cli(project, model="sonnet", effort="high")
        assert _argv(spawn)[4:8] == ["--model", "sonnet", "--effort", "high"]

    async def test_effort_none_omits_flag(self, project):
        _, spawn = await _run_cli(project, model="sonnet", effort=None)
        assert "--effort" not in _argv(spawn)


class TestPersonaFile:
    async def test_persona_file_appends_content(self, tmp_path, project):
        persona = tmp_path / "persona.md"
        persona.write_text("You are the \N{BLACK STAR} agent.\n", encoding="utf-8")
        _, spawn = await _run_cli(project, model="m", effort="e", persona_file=str(persona))
        argv = _argv(spawn)
        assert argv[8:10] == ["--append-system-prompt", "You are the \N{BLACK STAR} agent.\n"]

    async def test_missing_persona_raises_before_spawn(self, tmp_path, project):
        spawn = _spawn_mock()
        missing = str(tmp_path / "nope.md")
        with mock.patch.object(tools.asyncio, "create_subprocess_exec", spawn):
            with pytest.raises(FileNotFoundError, match="coding-agent persona not found"):
                await invoke_claude_cli("hi", str(project), timeout=5, persona_file=missing)
        spawn.assert_not_called()

    async def test_directory_persona_raises_before_spawn(self, tmp_path, project):
        spawn = _spawn_mock()
        with mock.patch.object(tools.asyncio, "create_subprocess_exec", spawn):
            with pytest.raises(FileNotFoundError):
                await invoke_claude_cli("hi", str(project), timeout=5, persona_file=str(tmp_path))
        spawn.assert_not_called()

    async def test_persona_none_omits_flag(self, project):
        _, spawn = await _run_cli(project, persona_file=None)
        assert "--append-system-prompt" not in _argv(spawn)


class TestEnvironmentScrubbing:
    async def test_anthropic_api_key_stripped(self, project, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
        _, spawn = await _run_cli(project)
        assert "ANTHROPIC_API_KEY" not in _child_env(spawn)
        assert os.environ["ANTHROPIC_API_KEY"] == "sk-secret"

    async def test_host_project_root_stripped(self, project, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")
        _, spawn = await _run_cli(project)
        assert "HOST_PROJECT_ROOT" not in _child_env(spawn)
        assert os.environ["HOST_PROJECT_ROOT"] == "/host/root"

    async def test_compose_variables_stripped(self, project, monkeypatch):
        assert tools._COMPOSE_PREFIX == "COMPOSE_"
        stripped = [
            "COMPOSE_PROJECT_NAME",
            "COMPOSE_FILE",
            "COMPOSE_PROFILES",
            "COMPOSE_ENV_FILES",
            "COMPOSE_X",
        ]
        kept = ["COMPOSEX", "DOCKER_COMPOSE_X", "MY_COMPOSE_PROJECT_NAME", "compose_project_name"]
        for name in stripped + kept:
            monkeypatch.setenv(name, "v-" + name)
        _, spawn = await _run_cli(project)
        env = _child_env(spawn)
        for name in stripped:
            assert name not in env
            assert os.environ[name] == "v-" + name
        for name in kept:
            assert env[name] == "v-" + name

    def test_dead_otel_vars_by_value(self):
        assert tools._DEAD_OTEL_VARS == (
            "CLAUDE_CODE_ENABLE_TELEMETRY",
            "OTEL_LOGS_EXPORTER",
            "OTEL_EXPORTER_OTLP_PROTOCOL",
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
            "OTEL_EXPORTER_OTLP_HEADERS",
            "OTEL_LOGS_EXPORT_INTERVAL",
            "OTEL_LOG_USER_PROMPTS",
        )

    async def test_dead_otel_vars_not_injected(self, project, monkeypatch):
        for name in tools._DEAD_OTEL_VARS:
            monkeypatch.delenv(name, raising=False)
        _, spawn = await _run_cli(project)
        env = _child_env(spawn)
        assert not [n for n in tools._DEAD_OTEL_VARS if n in env]

    async def test_dead_otel_vars_scrubbed_when_exported(self, project, monkeypatch):
        for name in tools._DEAD_OTEL_VARS:
            monkeypatch.setenv(name, "1")
        _, spawn = await _run_cli(project)
        env = _child_env(spawn)
        assert not [n for n in tools._DEAD_OTEL_VARS if n in env]
        assert os.environ["OTEL_LOGS_EXPORTER"] == "1"

    async def test_calling_session_variables_stripped(self, project, monkeypatch):
        stripped = [
            "DELTA_SHELL_GUARD",
            "CLAUDECODE",
            "CLAUDE_PID",
            "CLAUDE_EFFORT",
            "CLAUDE_CODE_ENTRYPOINT",
            "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_CODE_SESSION_TOKEN",
        ]
        kept = ["CLAUDE_API_KEY", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN"]
        for name in stripped + kept:
            monkeypatch.setenv(name, "v-" + name)
        _, spawn = await _run_cli(project)
        env = _child_env(spawn)
        for name in stripped:
            assert name not in env
            assert os.environ[name] == "v-" + name
        for name in kept:
            assert env[name] == "v-" + name
            assert os.environ[name] == "v-" + name

    def test_calling_session_predicate(self):
        assert _is_calling_session_var("DELTA_SHELL_GUARD")
        assert _is_calling_session_var("CLAUDE_CODE_X")
        assert not _is_calling_session_var("CLAUDE_CODE_OAUTH_TOKEN")
        assert not _is_calling_session_var("CLAUDE_API_KEY")
        assert not _is_calling_session_var("CLAUDE_CONFIG_DIR")
        assert not _is_calling_session_var("CLAUDE_CODEX")

    async def test_tracing_variables_stripped(self, project, monkeypatch):
        assert tools._TRACING_VARS == (
            "TRACE_TO_LANGSMITH",
            "CC_LANGSMITH_API_KEY",
            "CC_LANGSMITH_PROJECT",
        )
        monkeypatch.setenv("GOOGLE_API_KEY", "g-key")
        for name in tools._TRACING_VARS:
            monkeypatch.setenv(name, "t-" + name)
        _, spawn = await _run_cli(project)
        env = _child_env(spawn)
        for name in tools._TRACING_VARS:
            assert name not in env
            assert os.environ[name] == "t-" + name
        assert env["GOOGLE_API_KEY"] == "g-key"

    @pytest.mark.parametrize("initial", [None, "0"])
    async def test_foreman_session_marker(self, project, monkeypatch, initial):
        assert tools._FOREMAN_SESSION_VAR == "DELTA_FOREMAN_SESSION"
        if initial is None:
            monkeypatch.delenv("DELTA_FOREMAN_SESSION", raising=False)
        else:
            monkeypatch.setenv("DELTA_FOREMAN_SESSION", initial)
        _, spawn = await _run_cli(project)
        assert _child_env(spawn)["DELTA_FOREMAN_SESSION"] == "1"
        assert os.environ.get("DELTA_FOREMAN_SESSION") == initial

    async def test_wrapper_has_no_logger(self):
        assert not hasattr(tools, "logger")


class TestIsolatedTmpdir:
    def test_slug_example(self, monkeypatch):
        monkeypatch.setattr(tools, "_CODER_TMPDIR_ROOT", "/tmp")
        assert _coder_tmpdir("/Users/a b/my_proj.v2/data/x-56-1") == Path(
            "/tmp/dl-Users-a-b-my-proj-v2-data-x-56-1"
        )

    def test_constants(self):
        assert tools._CODER_TMPDIR_PREFIX == "dl"

    def test_root_constant_by_value(self):
        # The autouse fixture patches the live attribute, so read the declared value.
        import ast

        tree = ast.parse(Path(tools.__file__).read_text(encoding="utf-8"))
        declared = {
            node.target.id: node.value.value
            for node in tree.body
            if isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Constant)
        }
        assert declared["_CODER_TMPDIR_ROOT"] == "/tmp"

    async def test_child_tmpdir_is_root_dl_slug(self, project, monkeypatch, _tmpdir_root):
        monkeypatch.setenv("TMPDIR", "/tmp")
        _, spawn = await _run_cli(project)
        slug = "".join(c if c.isalnum() and c.isascii() else "-" for c in str(project.resolve()))
        expected = _tmpdir_root / f"dl{slug}"
        assert _child_env(spawn)["TMPDIR"] == str(expected)
        assert expected.is_dir()
        assert os.environ["TMPDIR"] == "/tmp"

    async def test_tmpdir_is_not_a_git_repository(self, project):
        _, spawn = await _run_cli(project)
        tmp = Path(_child_env(spawn)["TMPDIR"])
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=tmp,
            env=env,
            capture_output=True,
            timeout=10,
        )
        assert result.returncode != 0

    async def test_repeated_calls_preserve_files(self, project):
        _, spawn = await _run_cli(project)
        tmp = Path(_child_env(spawn)["TMPDIR"])
        (tmp / "keep.txt").write_text("x")
        _, spawn = await _run_cli(project)
        assert Path(_child_env(spawn)["TMPDIR"]) == tmp
        assert (tmp / "keep.txt").read_text() == "x"

    async def test_distinct_projects_get_distinct_directories(self, tmp_path, project):
        other = tmp_path / "other"
        other.mkdir()
        _, spawn_a = await _run_cli(project)
        _, spawn_b = await _run_cli(other)
        assert _child_env(spawn_a)["TMPDIR"] != _child_env(spawn_b)["TMPDIR"]

    async def test_relative_project_path_uses_resolved_slug(self, project, monkeypatch):
        monkeypatch.chdir(project.parent)
        spawn = _spawn_mock()
        with mock.patch.object(tools.asyncio, "create_subprocess_exec", spawn):
            await invoke_claude_cli("hi", "proj", timeout=5)
        assert _child_env(spawn)["TMPDIR"] == str(_coder_tmpdir(project.resolve()))
        assert Path(_child_env(spawn)["TMPDIR"]).is_dir()

    async def test_missing_project_does_not_create_directory(self, tmp_path):
        missing = tmp_path / "missing"
        spawn = _spawn_mock()
        with mock.patch.object(tools.asyncio, "create_subprocess_exec", spawn):
            await invoke_claude_cli("hi", str(missing), timeout=5)
        tmp = Path(_child_env(spawn)["TMPDIR"])
        assert tmp == _coder_tmpdir(missing)
        assert not tmp.exists()


class TestContainerFlags:
    async def _argv_for(self, **kwargs):
        spawn = _spawn_mock()
        with mock.patch.object(tools.asyncio, "create_subprocess_exec", spawn):
            await execute_command_in_container("box", "echo hi", timeout=5, **kwargs)
        return list(spawn.call_args.args)

    async def test_workdir_passes_flag(self):
        assert await self._argv_for(workdir="/app") == [
            "docker", "exec", "-w", "/app", "box", "sh", "-c", "echo hi",
        ]

    async def test_workdir_none_omits_flag(self):
        argv = await self._argv_for(workdir=None)
        assert argv == ["docker", "exec", "box", "sh", "-c", "echo hi"]
        assert "-t" not in argv

    async def test_empty_workdir_preserved(self):
        argv = await self._argv_for(workdir="")
        assert argv[2:4] == ["-w", ""]


class TestTimeoutResolution:
    async def test_none_calls_get_foreman_timeout(self, project):
        spawn = _spawn_mock()
        with mock.patch.object(tools.asyncio, "create_subprocess_exec", spawn):
            with mock.patch.object(tools, "get_foreman_timeout", return_value=123) as gft:
                with mock.patch.object(
                    tools, "_communicate_or_kill_group", mock.AsyncMock(return_value=(b"", b""))
                ) as comm:
                    await invoke_claude_cli("hi", str(project))
        gft.assert_called_once_with()
        assert comm.call_args.kwargs["timeout"] == 123

    async def test_explicit_timeout_skips_get_foreman_timeout(self, project):
        spawn = _spawn_mock()
        with mock.patch.object(tools.asyncio, "create_subprocess_exec", spawn):
            with mock.patch.object(tools, "get_foreman_timeout") as gft:
                with mock.patch.object(
                    tools, "_communicate_or_kill_group", mock.AsyncMock(return_value=(b"", b""))
                ) as comm:
                    await invoke_claude_cli("hi", str(project), timeout=450)
        gft.assert_not_called()
        assert comm.call_args.kwargs["timeout"] == 450
