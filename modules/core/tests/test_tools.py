"""Unit tests for the execution tools (app.core.tools)."""
import asyncio
import inspect
import os
import signal
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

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

PRIOR_EXPORTS = [
    "Thread",
    "ThreadRepository",
    "GraphState",
    "create_llm_client",
    "load_workflow_config",
    "get_default_claude_model",
    "get_default_gemini_model",
    "get_foreman_timeout",
    "LSEAgent",
    "strip_markdown_fences",
]


class FakeProcess:
    def __init__(self, stdout=b"", stderr=b"", returncode=0, pid=424242):
        self._out = stdout
        self._err = stderr
        self.returncode = returncode
        self.pid = pid

    async def communicate(self):
        return self._out, self._err

    async def wait(self):
        return self.returncode


def _spawn_mock(process=None):
    return AsyncMock(return_value=process if process is not None else FakeProcess())


@pytest.fixture(autouse=True)
def coder_root(tmp_path, monkeypatch):
    root = tmp_path / "coder-root"
    root.mkdir()
    monkeypatch.setattr(tools, "_CODER_TMPDIR_ROOT", str(root))
    return root


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "proj"
    path.mkdir()
    return path


async def _run_cli(project, **kwargs):
    """Run invoke_claude_cli over a fake process; return (spawn mock, result)."""
    spawn = _spawn_mock()
    kwargs.setdefault("timeout", 5)
    with patch("app.core.tools.asyncio.create_subprocess_exec", spawn):
        result = await invoke_claude_cli("hello", str(project), **kwargs)
    return spawn, result


def _child_env(spawn):
    return spawn.call_args.kwargs["env"]


def _is_dead(pid):
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        try:
            state = stat.read_text().rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            return True
        return state in ("Z", "X")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


async def _wait_for_file(path, limit=5.0):
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return int(path.read_text().strip())
        await asyncio.sleep(0.02)
    raise AssertionError(f"{path} never written")


def _write_script(path, body):
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


# --- exports -----------------------------------------------------------------

class TestExports:
    def test_new_exports_present(self):
        assert app.core.execute_command_in_container is execute_command_in_container
        assert app.core.invoke_claude_cli is invoke_claude_cli
        assert "execute_command_in_container" in app.core.__all__
        assert "invoke_claude_cli" in app.core.__all__

    @pytest.mark.parametrize("name", PRIOR_EXPORTS)
    def test_no_prior_export_removed(self, name):
        assert name in app.core.__all__
        assert hasattr(app.core, name)


# --- constants by value ------------------------------------------------------

class TestConstants:
    def test_reap_timeout_value(self):
        assert tools._REAP_TIMEOUT_SECONDS == 2

    def test_container_timeout_default(self):
        sig = inspect.signature(execute_command_in_container)
        assert sig.parameters["timeout"].default == 300

    def test_dead_otel_vars_exact(self):
        assert tools._DEAD_OTEL_VARS == (
            "CLAUDE_CODE_ENABLE_TELEMETRY",
            "OTEL_LOGS_EXPORTER",
            "OTEL_EXPORTER_OTLP_PROTOCOL",
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
            "OTEL_EXPORTER_OTLP_HEADERS",
            "OTEL_LOGS_EXPORT_INTERVAL",
            "OTEL_LOG_USER_PROMPTS",
        )

    def test_tracing_vars_exact(self):
        assert tools._TRACING_VARS == (
            "TRACE_TO_LANGSMITH",
            "CC_LANGSMITH_API_KEY",
            "CC_LANGSMITH_PROJECT",
        )

    def test_other_literals(self):
        assert tools._COMPOSE_PREFIX == "COMPOSE_"
        assert tools._FOREMAN_SESSION_VAR == "DELTA_FOREMAN_SESSION"
        assert tools._SHELL_GUARD_VAR == "DELTA_SHELL_GUARD"
        assert tools._CLAUDE_SESSION_VARS == ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT")
        assert tools._CLAUDE_SESSION_PREFIX == "CLAUDE_CODE_"
        assert tools._CLAUDE_LOGIN_VARS == ("CLAUDE_CODE_OAUTH_TOKEN",)

    def test_coder_tmpdir_literals_in_source(self):
        # Read the module-level defaults from source: the autouse fixture patches the root.
        src = Path(tools.__file__).read_text(encoding="utf-8")
        assert '_CODER_TMPDIR_ROOT: str = "/tmp"' in src
        assert '_CODER_TMPDIR_PREFIX: str = "dl"' in src
        assert tools._CODER_TMPDIR_PREFIX == "dl"

    def test_is_calling_session_var(self):
        for name in ("DELTA_SHELL_GUARD", "CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "CLAUDE_CODE_X"):
            assert _is_calling_session_var(name)
        for name in ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_API_KEY", "CLAUDE_CONFIG_DIR", "PATH"):
            assert not _is_calling_session_var(name)


# --- _communicate_or_kill_group ----------------------------------------------

class TestCommunicateOrKillGroup:
    async def test_success_returns_streams(self):
        assert await _communicate_or_kill_group(FakeProcess(b"a", b"b"), timeout=5) == (b"a", b"b")

    async def test_timeout_kills_group_reaps_once_and_reraises(self):
        process = MagicMock()
        process.pid = 4321
        process.communicate = AsyncMock(side_effect=asyncio.TimeoutError)
        process.wait = AsyncMock(return_value=0)
        with patch("app.core.tools.os.killpg", side_effect=ProcessLookupError) as killpg:
            with pytest.raises(asyncio.TimeoutError):
                await _communicate_or_kill_group(process, timeout=1)
        killpg.assert_called_once_with(4321, signal.SIGKILL)
        assert process.wait.await_count == 1

    async def test_hung_wait_is_bounded(self, monkeypatch):
        monkeypatch.setattr(tools, "_REAP_TIMEOUT_SECONDS", 0.05)

        async def forever():
            await asyncio.Event().wait()

        process = MagicMock()
        process.pid = 4321
        process.communicate = AsyncMock(side_effect=asyncio.TimeoutError)
        process.wait = forever
        with patch("app.core.tools.os.killpg"):
            start = time.monotonic()
            with pytest.raises(asyncio.TimeoutError):
                await _communicate_or_kill_group(process, timeout=1)
        assert time.monotonic() - start < 1.5

    async def test_cancellation_kills_group_and_reraises(self):
        process = MagicMock()
        process.pid = 99
        process.communicate = AsyncMock(side_effect=asyncio.CancelledError)
        process.wait = AsyncMock(return_value=0)
        with patch("app.core.tools.os.killpg") as killpg:
            with pytest.raises(asyncio.CancelledError):
                await _communicate_or_kill_group(process, timeout=None)
        killpg.assert_called_once_with(99, signal.SIGKILL)
        assert process.wait.await_count == 1


# --- real subprocess tests ---------------------------------------------------

class TestProcessGroupDiscipline:
    async def test_a_cli_hang_held_by_a_grandchild_is_bounded(self, tmp_path, project):
        pidfile = tmp_path / "gc.pid"
        cli = tmp_path / "fake_claude"
        _write_script(cli, f"sleep 300 &\necho $! > {pidfile}\nwait\n")
        start = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await invoke_claude_cli("p", str(project), claude_cli_path=str(cli), timeout=1)
        assert time.monotonic() - start < 1 + tools._REAP_TIMEOUT_SECONDS + 1
        grandchild = int(pidfile.read_text().strip())
        await asyncio.sleep(0.2)
        assert _is_dead(grandchild)

    async def test_a_container_command_hang_held_by_a_grandchild_is_bounded(
        self, tmp_path, monkeypatch
    ):
        pidfile = tmp_path / "gc.pid"
        bindir = tmp_path / "bin"
        bindir.mkdir()
        _write_script(bindir / "docker", f"sleep 300 &\necho $! > {pidfile}\nwait\n")
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
        start = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await execute_command_in_container("box", "sleep 100", timeout=1)
        assert time.monotonic() - start < 1 + tools._REAP_TIMEOUT_SECONDS + 1
        grandchild = int(pidfile.read_text().strip())
        await asyncio.sleep(0.2)
        assert _is_dead(grandchild)

    async def test_cancelling_the_cli_kills_its_process_group(self, tmp_path, project):
        pidfile = tmp_path / "gc.pid"
        cli = tmp_path / "fake_claude"
        _write_script(cli, f"sleep 300 &\necho $! > {pidfile}\nwait\n")
        task = asyncio.create_task(
            invoke_claude_cli("p", str(project), claude_cli_path=str(cli), timeout=60)
        )
        grandchild = await _wait_for_file(pidfile)
        assert not _is_dead(grandchild)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.2)
        assert _is_dead(grandchild)

    async def test_both_wrappers_start_the_child_in_its_own_session(self, project):
        spawn = _spawn_mock()
        with patch("app.core.tools.asyncio.create_subprocess_exec", spawn):
            await execute_command_in_container("box", "x", timeout=5)
        assert spawn.call_args.kwargs["start_new_session"] is True
        spawn, _ = await _run_cli(project)
        assert spawn.call_args.kwargs["start_new_session"] is True

    async def test_real_child_is_a_session_leader(self, tmp_path, project):
        out = tmp_path / "ids"
        cli = tmp_path / "fake_claude"
        _write_script(cli, f'echo "$$ $(ps -o sid= -p $$ | tr -d " ")" > {out}\n')
        await invoke_claude_cli("p", str(project), claude_cli_path=str(cli), timeout=10)
        pid, sid = out.read_text().split()
        assert pid == sid


# --- execute_command_in_container --------------------------------------------

class TestExecuteCommandInContainer:
    async def test_argv_without_workdir(self):
        spawn = _spawn_mock(FakeProcess(b"o", b"e", returncode=3))
        with patch("app.core.tools.asyncio.create_subprocess_exec", spawn):
            result = await execute_command_in_container("box", "echo hi")
        assert result == (3, "o", "e")
        assert spawn.call_args.args == ("docker", "exec", "box", "sh", "-c", "echo hi")
        kwargs = spawn.call_args.kwargs
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert "shell" not in kwargs
        assert "-t" not in spawn.call_args.args

    async def test_workdir_flag(self):
        spawn = _spawn_mock()
        with patch("app.core.tools.asyncio.create_subprocess_exec", spawn):
            await execute_command_in_container("box", "x", workdir="/app")
        assert spawn.call_args.args == ("docker", "exec", "-w", "/app", "box", "sh", "-c", "x")

    async def test_empty_workdir_passes_through(self):
        spawn = _spawn_mock()
        with patch("app.core.tools.asyncio.create_subprocess_exec", spawn):
            await execute_command_in_container("box", "x", workdir="")
        assert spawn.call_args.args == ("docker", "exec", "-w", "", "box", "sh", "-c", "x")

    async def test_timeout_forwarded_by_keyword(self):
        comm = AsyncMock(return_value=(b"", b""))
        with patch("app.core.tools.asyncio.create_subprocess_exec", _spawn_mock()), patch(
            "app.core.tools._communicate_or_kill_group", comm
        ):
            await execute_command_in_container("box", "x", timeout=7)
        assert comm.call_args.kwargs["timeout"] == 7


# --- invoke_claude_cli: argv ---------------------------------------------------

class TestCliFlags:
    async def test_mandatory_flags_and_cwd(self, project):
        spawn, result = await _run_cli(project)
        args = spawn.call_args.args
        assert args[0] == "claude"
        assert args[1:3] == ("-p", "hello")
        assert args[3] == "--dangerously-skip-permissions"
        assert len(args) == 4
        kwargs = spawn.call_args.kwargs
        assert kwargs["cwd"] == str(project)
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert result == (0, "", "")

    async def test_custom_cli_path(self, project):
        spawn, _ = await _run_cli(project, claude_cli_path="/opt/claude")
        assert spawn.call_args.args[0] == "/opt/claude"

    async def test_model_long_form(self, project):
        spawn, _ = await _run_cli(project, model="opus")
        args = spawn.call_args.args
        assert args[4:6] == ("--model", "opus")
        assert "-m" not in args

    async def test_model_none_omitted(self, project):
        spawn, _ = await _run_cli(project, model=None)
        assert "--model" not in spawn.call_args.args

    async def test_empty_model_passes_through(self, project):
        spawn, _ = await _run_cli(project, model="")
        args = spawn.call_args.args
        assert args[4:6] == ("--model", "")

    async def test_effort_follows_model(self, project):
        spawn, _ = await _run_cli(project, model="opus", effort="high")
        args = spawn.call_args.args
        assert args[4:8] == ("--model", "opus", "--effort", "high")

    async def test_effort_none_omitted(self, project):
        spawn, _ = await _run_cli(project, model="opus", effort=None)
        assert "--effort" not in spawn.call_args.args

    async def test_persona_file_appends_content(self, tmp_path, project):
        persona = tmp_path / "persona.md"
        persona.write_text("You are the agent.\nLine two ✓\n", encoding="utf-8")
        spawn, _ = await _run_cli(project, model="opus", effort="high", persona_file=str(persona))
        args = spawn.call_args.args
        assert args[4:] == (
            "--model", "opus", "--effort", "high",
            "--append-system-prompt", "You are the agent.\nLine two ✓\n",
        )

    async def test_missing_persona_raises_before_spawn(self, tmp_path, project):
        spawn = _spawn_mock()
        with patch("app.core.tools.asyncio.create_subprocess_exec", spawn):
            with pytest.raises(FileNotFoundError) as exc:
                await invoke_claude_cli(
                    "p", str(project), timeout=5, persona_file=str(tmp_path / "nope.md")
                )
        assert str(exc.value) == f"coding-agent persona not found: {tmp_path / 'nope.md'}"
        spawn.assert_not_called()

    async def test_directory_persona_raises_before_spawn(self, tmp_path, project):
        spawn = _spawn_mock()
        with patch("app.core.tools.asyncio.create_subprocess_exec", spawn):
            with pytest.raises(FileNotFoundError):
                await invoke_claude_cli("p", str(project), timeout=5, persona_file=str(tmp_path))
        spawn.assert_not_called()

    async def test_persona_none_omits_flag(self, project):
        spawn, _ = await _run_cli(project, persona_file=None)
        assert "--append-system-prompt" not in spawn.call_args.args


# --- invoke_claude_cli: timeout, results, decoding ---------------------------

class TestCliTimeoutAndResults:
    async def test_timeout_forwarded_by_keyword(self, project):
        comm = AsyncMock(return_value=(b"", b""))
        with patch("app.core.tools.asyncio.create_subprocess_exec", _spawn_mock()), patch(
            "app.core.tools._communicate_or_kill_group", comm
        ):
            await invoke_claude_cli("p", str(project), timeout=42)
        assert comm.call_args.kwargs["timeout"] == 42

    async def test_timeout_none_resolves_via_config(self, project):
        comm = AsyncMock(return_value=(b"", b""))
        with patch("app.core.tools.asyncio.create_subprocess_exec", _spawn_mock()), patch(
            "app.core.tools._communicate_or_kill_group", comm
        ), patch("app.core.tools.get_foreman_timeout", return_value=777) as getter:
            await invoke_claude_cli("p", str(project))
        getter.assert_called_once_with()
        assert comm.call_args.kwargs["timeout"] == 777

    async def test_config_failure_fails_loud_before_spawn(self, project):
        spawn = _spawn_mock()
        with patch("app.core.tools.asyncio.create_subprocess_exec", spawn), patch(
            "app.core.tools.get_foreman_timeout", side_effect=ValueError("bad")
        ):
            with pytest.raises(ValueError):
                await invoke_claude_cli("p", str(project))
        spawn.assert_not_called()

    async def test_exit_code_and_streams_preserved(self, project):
        spawn = _spawn_mock(FakeProcess(b"o", b"e", returncode=1))
        with patch("app.core.tools.asyncio.create_subprocess_exec", spawn):
            result = await invoke_claude_cli("p", str(project), timeout=5)
        assert result == (1, "o", "e")

    @pytest.mark.parametrize(
        "out,err", [(b"ok", b"\xff"), (b"\xff\xfe", b"")], ids=["bad-stderr", "bad-stdout"]
    )
    async def test_strict_decoding_in_both_wrappers(self, project, out, err):
        spawn = _spawn_mock(FakeProcess(out, err))
        with patch("app.core.tools.asyncio.create_subprocess_exec", spawn):
            with pytest.raises(UnicodeDecodeError):
                await invoke_claude_cli("p", str(project), timeout=5)
            with pytest.raises(UnicodeDecodeError):
                await execute_command_in_container("box", "x", timeout=5)


# --- invoke_claude_cli: environment --------------------------------------------

class TestEnvironment:
    async def test_anthropic_api_key_and_host_project_root_stripped(self, project, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk")
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host")
        before = dict(os.environ)
        spawn, _ = await _run_cli(project)
        env = _child_env(spawn)
        assert "ANTHROPIC_API_KEY" not in env
        assert "HOST_PROJECT_ROOT" not in env
        assert os.environ["ANTHROPIC_API_KEY"] == "sk"
        assert os.environ["HOST_PROJECT_ROOT"] == "/host"
        assert dict(os.environ) == before

    async def test_compose_prefix_stripped_case_sensitively(self, project, monkeypatch):
        stripped = [
            "COMPOSE_PROJECT_NAME", "COMPOSE_FILE", "COMPOSE_PROFILES",
            "COMPOSE_ENV_FILES", "COMPOSE_X",
        ]
        kept = ["COMPOSEX", "DOCKER_COMPOSE_X", "MY_COMPOSE_PROJECT_NAME", "compose_project_name"]
        for name in stripped + kept:
            monkeypatch.setenv(name, "v")
        spawn, _ = await _run_cli(project)
        env = _child_env(spawn)
        for name in stripped:
            assert name not in env
            assert os.environ[name] == "v"
        for name in kept:
            assert env[name] == "v"

    async def test_dead_otel_vars_not_injected(self, project, monkeypatch):
        for var in tools._DEAD_OTEL_VARS:
            monkeypatch.delenv(var, raising=False)
        spawn, _ = await _run_cli(project)
        env = _child_env(spawn)
        for var in tools._DEAD_OTEL_VARS:
            assert var not in env

    async def test_dead_otel_vars_scrubbed_when_exported(self, project, monkeypatch):
        for var in tools._DEAD_OTEL_VARS:
            monkeypatch.setenv(var, "1")
        spawn, _ = await _run_cli(project)
        env = _child_env(spawn)
        for var in tools._DEAD_OTEL_VARS:
            assert var not in env
            assert os.environ[var] == "1"

    async def test_calling_session_scrub(self, project, monkeypatch):
        gone = [
            "DELTA_SHELL_GUARD", "CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT",
            "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT", "CLAUDE_CODE_EXECPATH",
        ]
        kept = {
            "CLAUDE_API_KEY": "k", "CLAUDE_CONFIG_DIR": "/cfg", "CLAUDE_CODE_OAUTH_TOKEN": "tok",
        }
        for name in gone:
            monkeypatch.setenv(name, "x")
        for name, value in kept.items():
            monkeypatch.setenv(name, value)
        spawn, _ = await _run_cli(project)
        env = _child_env(spawn)
        for name in gone:
            assert name not in env
            assert os.environ[name] == "x"
        for name, value in kept.items():
            assert env[name] == value
            assert os.environ[name] == value

    async def test_tracing_scrub(self, project, monkeypatch):
        monkeypatch.setenv("GOOGLE_API_KEY", "gkey")
        for var in tools._TRACING_VARS:
            monkeypatch.setenv(var, "t")
        spawn, _ = await _run_cli(project)
        env = _child_env(spawn)
        for var in tools._TRACING_VARS:
            assert var not in env
            assert os.environ[var] == "t"
        assert env["GOOGLE_API_KEY"] == "gkey"
        assert os.environ["GOOGLE_API_KEY"] == "gkey"

    async def test_tracing_vars_not_injected(self, project, monkeypatch):
        for var in tools._TRACING_VARS:
            monkeypatch.delenv(var, raising=False)
        spawn, _ = await _run_cli(project)
        for var in tools._TRACING_VARS:
            assert var not in _child_env(spawn)

    @pytest.mark.parametrize("initial", [None, "0"])
    async def test_foreman_session_marker(self, project, monkeypatch, initial):
        if initial is None:
            monkeypatch.delenv("DELTA_FOREMAN_SESSION", raising=False)
        else:
            monkeypatch.setenv("DELTA_FOREMAN_SESSION", initial)
        spawn, _ = await _run_cli(project)
        assert _child_env(spawn)["DELTA_FOREMAN_SESSION"] == "1"
        assert os.environ.get("DELTA_FOREMAN_SESSION") == initial


# --- coder temporary directory -------------------------------------------------

class TestCoderTmpdir:
    def test_slug_by_value(self, monkeypatch):
        monkeypatch.setattr(tools, "_CODER_TMPDIR_ROOT", "/tmp")
        assert _coder_tmpdir("/Users/a b/my_proj.v2/data/x-56-1") == Path(
            "/tmp/dl-Users-a-b-my-proj-v2-data-x-56-1"
        )

    def test_no_legacy_namespace_in_prefix(self):
        assert tools._CODER_TMPDIR_PREFIX == "dl"

    async def test_child_tmpdir_created_and_outside_git(self, project, coder_root, monkeypatch):
        monkeypatch.setenv("TMPDIR", "/tmp")
        spawn, _ = await _run_cli(project)
        slug = "".join(c if c.isalnum() else "-" for c in str(project.resolve()))
        expected = coder_root / f"dl{slug}"
        assert _child_env(spawn)["TMPDIR"] == str(expected)
        assert expected.is_dir()
        assert os.environ["TMPDIR"] == "/tmp"
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=expected, capture_output=True, text=True, timeout=10,
            env={**os.environ, "GIT_CEILING_DIRECTORIES": str(coder_root.parent)},
        )
        assert result.returncode != 0

    async def test_second_call_keeps_existing_files(self, project):
        spawn, _ = await _run_cli(project)
        tmp = Path(_child_env(spawn)["TMPDIR"])
        (tmp / "keep.txt").write_text("kept")
        spawn, _ = await _run_cli(project)
        assert (Path(_child_env(spawn)["TMPDIR"]) / "keep.txt").read_text() == "kept"

    async def test_another_project_gets_another_directory(self, tmp_path, project):
        other = tmp_path / "other"
        other.mkdir()
        spawn, _ = await _run_cli(project)
        first = _child_env(spawn)["TMPDIR"]
        spawn, _ = await _run_cli(other)
        second = _child_env(spawn)["TMPDIR"]
        assert first != second
        assert Path(second).is_dir()

    async def test_relative_project_path_uses_resolved_slug(self, project, monkeypatch):
        monkeypatch.chdir(project.parent)
        spawn, _ = await _run_cli(Path("proj"))
        assert _child_env(spawn)["TMPDIR"] == str(_coder_tmpdir(str(project)))
        assert _coder_tmpdir("proj") == _coder_tmpdir(str(project))
        assert Path(_child_env(spawn)["TMPDIR"]).is_dir()

    async def test_missing_project_makes_no_directory(self, tmp_path, coder_root):
        missing = tmp_path / "does-not-exist"
        spawn, _ = await _run_cli(missing)
        expected = _coder_tmpdir(str(missing))
        assert _child_env(spawn)["TMPDIR"] == str(expected)
        assert not expected.exists()
        assert list(coder_root.iterdir()) == []
