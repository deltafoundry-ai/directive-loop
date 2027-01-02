"""Tests for ``app.core.tools``. No test runs the real Claude CLI or Docker."""

import asyncio
import inspect
import logging
import os
import re
import signal
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

import app.core
import app.core.tools as tools
from app.core import execute_command_in_container, invoke_claude_cli

REAL_TMPDIR_ROOT = tools._CODER_TMPDIR_ROOT
REAL_CREATE_SUBPROCESS_EXEC = asyncio.create_subprocess_exec


class FakeProcess:
    """A child that has already finished."""

    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.pid = 4242
        self.returncode = returncode
        self._output = (stdout, stderr)

    async def communicate(self):
        return self._output

    async def wait(self):
        return self.returncode


class Spawn:
    """Stands in for ``asyncio.create_subprocess_exec`` and records each call."""

    def __init__(self):
        self.calls = []
        self.process = FakeProcess()

    async def __call__(self, *args, **kwargs):
        self.calls.append((list(args), kwargs))
        return self.process

    @property
    def args(self):
        return self.calls[-1][0]

    @property
    def kwargs(self):
        return self.calls[-1][1]


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    """Supply a ``workflow.yaml`` and keep child temp directories in ``tmp_path``."""
    personas = tmp_path / "blueprints" / "personas"
    personas.mkdir(parents=True)
    (personas / "workflow.yaml").write_text(
        "defaults:\n  foreman_timeout: 30\n", encoding="utf-8"
    )
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path / "blueprints"))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tools, "_CODER_TMPDIR_ROOT", str(scratch))


@pytest.fixture
def spawn(monkeypatch):
    fake = Spawn()
    monkeypatch.setattr(tools.asyncio, "create_subprocess_exec", fake)
    return fake


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "project"
    path.mkdir()
    return path


async def child_env(spawn, project_path):
    """Invoke the CLI and return the environment its child received."""
    before = dict(os.environ)
    await invoke_claude_cli("p", str(project_path))
    assert dict(os.environ) == before
    return spawn.kwargs["env"]


class TestClaudeArguments:
    async def test_base_arguments(self, spawn, project):
        await invoke_claude_cli("do `this` | that", str(project))

        assert spawn.args == [
            "claude",
            "-p",
            "do `this` | that",
            "--dangerously-skip-permissions",
        ]
        assert spawn.kwargs["cwd"] == str(project)
        assert spawn.kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert spawn.kwargs["stdout"] == asyncio.subprocess.PIPE
        assert spawn.kwargs["stderr"] == asyncio.subprocess.PIPE
        assert "shell" not in spawn.kwargs

    async def test_model_uses_the_long_form_flag(self, spawn, project):
        await invoke_claude_cli("p", str(project), "/opt/claude", model="m-1")

        assert spawn.args[0] == "/opt/claude"
        assert spawn.args[3] == "--dangerously-skip-permissions"
        assert spawn.args[4:] == ["--model", "m-1"]
        assert "-m" not in spawn.args

    async def test_empty_model_is_passed_through(self, spawn, project):
        await invoke_claude_cli("p", str(project), model="")

        assert spawn.args[4:] == ["--model", ""]

    async def test_effort_follows_the_model(self, spawn, project):
        await invoke_claude_cli("p", str(project), model="m", effort="high")

        assert spawn.args[-4:] == ["--model", "m", "--effort", "high"]

    async def test_effort_none_omits_the_flag(self, spawn, project):
        await invoke_claude_cli("p", str(project), model="m", effort=None)

        assert "--effort" not in spawn.args

    async def test_persona_file_appends_content(self, spawn, project, tmp_path):
        persona = tmp_path / "persona.md"
        persona.write_text("# Persona\nBuild it.\n", encoding="utf-8")

        await invoke_claude_cli(
            "p", str(project), model="m", effort="low", persona_file=str(persona)
        )

        assert spawn.args[4:] == [
            "--model",
            "m",
            "--effort",
            "low",
            "--append-system-prompt",
            "# Persona\nBuild it.\n",
        ]

    async def test_missing_persona_raises_before_spawn(
        self, spawn, project, tmp_path
    ):
        with pytest.raises(FileNotFoundError, match="coding-agent persona not found"):
            await invoke_claude_cli(
                "p", str(project), persona_file=str(tmp_path / "absent.md")
            )

        assert spawn.calls == []

    async def test_directory_persona_raises_before_spawn(
        self, spawn, project, tmp_path
    ):
        with pytest.raises(FileNotFoundError, match="coding-agent persona not found"):
            await invoke_claude_cli("p", str(project), persona_file=str(tmp_path))

        assert spawn.calls == []

    async def test_persona_none_omits_flag(self, spawn, project):
        await invoke_claude_cli("p", str(project), persona_file=None)

        assert "--append-system-prompt" not in spawn.args


class TestContainerArguments:
    async def test_arguments_without_workdir(self, spawn):
        await execute_command_in_container("box", "ls | wc -l")

        assert spawn.args == ["docker", "exec", "box", "sh", "-c", "ls | wc -l"]
        assert spawn.kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert spawn.kwargs["stdout"] == asyncio.subprocess.PIPE
        assert spawn.kwargs["stderr"] == asyncio.subprocess.PIPE
        assert "shell" not in spawn.kwargs

    @pytest.mark.parametrize("workdir", ["/app", ""])
    async def test_workdir_is_passed_when_not_none(self, spawn, workdir):
        await execute_command_in_container("box", "x", workdir=workdir)

        assert spawn.args == [
            "docker",
            "exec",
            "-w",
            workdir,
            "box",
            "sh",
            "-c",
            "x",
        ]


class TestTimeouts:
    def test_default_values(self):
        assert tools._REAP_TIMEOUT_SECONDS == 2
        signature = inspect.signature(execute_command_in_container)
        assert signature.parameters["timeout"].default == 300

    @pytest.fixture
    def collect(self, monkeypatch):
        mock = AsyncMock(return_value=(b"", b""))
        monkeypatch.setattr(tools, "_communicate_or_kill_group", mock)
        return mock

    async def test_cli_resolves_none_through_get_foreman_timeout(
        self, spawn, project, collect, monkeypatch
    ):
        monkeypatch.setattr(tools, "get_foreman_timeout", lambda: 123)

        await invoke_claude_cli("p", str(project))

        collect.assert_awaited_once_with(spawn.process, timeout=123)

    async def test_cli_forwards_an_explicit_timeout(
        self, spawn, project, collect, monkeypatch
    ):
        resolver = Mock()
        monkeypatch.setattr(tools, "get_foreman_timeout", resolver)

        await invoke_claude_cli("p", str(project), timeout=9)

        collect.assert_awaited_once_with(spawn.process, timeout=9)
        resolver.assert_not_called()

    async def test_cli_fails_loud_without_a_configured_timeout(
        self, spawn, project, tmp_path
    ):
        workflow = tmp_path / "blueprints" / "personas" / "workflow.yaml"
        workflow.write_text("defaults: {}\n", encoding="utf-8")

        with pytest.raises(ValueError, match="foreman_timeout"):
            await invoke_claude_cli("p", str(project))

        assert spawn.calls == []

    async def test_container_forwards_timeout_by_keyword(self, spawn, collect):
        await execute_command_in_container("box", "x", timeout=7)

        assert collect.await_args.kwargs["timeout"] == 7


class TestReturnValuesAndDecoding:
    async def test_cli_returns_exit_code_and_output(self, spawn, project):
        spawn.process = FakeProcess(1, b"o", b"e")

        assert await invoke_claude_cli("p", str(project)) == (1, "o", "e")

    async def test_container_returns_exit_code_and_output(self, spawn):
        spawn.process = FakeProcess(1, b"o", b"e")

        assert await execute_command_in_container("box", "x") == (1, "o", "e")

    @pytest.mark.parametrize(
        ("stdout", "stderr"), [(b"ok", b"\xff"), (b"\xff\xfe", b"")]
    )
    async def test_invalid_utf8_raises_from_both_wrappers(
        self, spawn, project, stdout, stderr
    ):
        spawn.process = FakeProcess(0, stdout, stderr)

        with pytest.raises(UnicodeDecodeError):
            await invoke_claude_cli("p", str(project))
        with pytest.raises(UnicodeDecodeError):
            await execute_command_in_container("box", "x")


def is_dead(pid):
    """Return whether ``pid`` is gone or a zombie."""
    try:
        os.kill(pid, 0)
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (ProcessLookupError, FileNotFoundError):
        return True
    return stat.rsplit(")", 1)[1].split()[0] == "Z"


async def wait_for_condition(condition, seconds=2.0):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.01)
    return True


class TestProcessGroupDiscipline:
    @pytest.fixture
    def hanging(self, tmp_path):
        """A fake executable whose background grandchild holds the pipes."""
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        pid_file = tmp_path / "grandchild.pid"
        script = bin_dir / "docker"
        script.write_text(
            "#!/bin/sh\n"
            "sleep 30 &\n"
            f'echo $! > "{pid_file}.part"\n'
            f'mv "{pid_file}.part" "{pid_file}"\n'
            "exec sleep 30\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        yield script, pid_file
        if pid_file.exists():
            pid = int(pid_file.read_text())
            if not is_dead(pid):
                os.kill(pid, signal.SIGKILL)

    async def assert_bounded(self, call, pid_file):
        started = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await call
        assert time.monotonic() - started < 0.3 + tools._REAP_TIMEOUT_SECONDS

        pid = int(pid_file.read_text())
        assert await wait_for_condition(lambda: is_dead(pid))

    async def test_a_cli_hang_held_by_a_grandchild_is_bounded(
        self, hanging, project
    ):
        script, pid_file = hanging

        await self.assert_bounded(
            invoke_claude_cli("p", str(project), str(script), timeout=0.3),
            pid_file,
        )

    async def test_a_container_command_hang_held_by_a_grandchild_is_bounded(
        self, hanging, monkeypatch
    ):
        script, pid_file = hanging
        monkeypatch.setenv("PATH", f"{script.parent}{os.pathsep}{os.environ['PATH']}")

        await self.assert_bounded(
            execute_command_in_container("box", "x", timeout=0.3), pid_file
        )

    async def test_cancelling_the_cli_kills_its_process_group(
        self, hanging, project, monkeypatch
    ):
        script, pid_file = hanging
        spawned = asyncio.Event()

        async def recording_exec(*args, **kwargs):
            process = await REAL_CREATE_SUBPROCESS_EXEC(*args, **kwargs)
            spawned.set()
            return process

        monkeypatch.setattr(tools.asyncio, "create_subprocess_exec", recording_exec)
        task = asyncio.create_task(
            invoke_claude_cli("p", str(project), str(script), timeout=15)
        )
        await spawned.wait()
        # The spawn has returned; now let the grandchild come into being.
        assert await wait_for_condition(pid_file.exists)

        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert time.monotonic() - started < tools._REAP_TIMEOUT_SECONDS

        pid = int(pid_file.read_text())
        assert await wait_for_condition(lambda: is_dead(pid))

    async def test_both_wrappers_start_the_child_in_its_own_session(
        self, spawn, project
    ):
        await invoke_claude_cli("p", str(project))
        await execute_command_in_container("box", "x")

        assert len(spawn.calls) == 2
        for _, kwargs in spawn.calls:
            assert kwargs["start_new_session"] is True

    @pytest.fixture
    def killpg(self, monkeypatch):
        mock = Mock()
        monkeypatch.setattr(tools.os, "killpg", mock)
        return mock

    @staticmethod
    def fake_process(communicate, wait):
        return Mock(pid=4242, communicate=communicate, wait=wait)

    async def test_timeout_with_group_already_gone(self, killpg):
        original = asyncio.TimeoutError("original")
        killpg.side_effect = ProcessLookupError
        process = self.fake_process(AsyncMock(side_effect=original), AsyncMock())

        with pytest.raises(asyncio.TimeoutError) as raised:
            await tools._communicate_or_kill_group(process, timeout=5)

        assert raised.value is original
        killpg.assert_called_once_with(4242, signal.SIGKILL)
        process.wait.assert_awaited_once()

    @pytest.mark.parametrize("error", [asyncio.TimeoutError, asyncio.CancelledError])
    async def test_a_hanging_reap_does_not_replace_the_error(
        self, killpg, monkeypatch, error
    ):
        monkeypatch.setattr(tools, "_REAP_TIMEOUT_SECONDS", 0.05)

        async def never():
            await asyncio.Event().wait()

        process = self.fake_process(AsyncMock(side_effect=error("original")), never)
        started = time.monotonic()

        with pytest.raises(error) as raised:
            await tools._communicate_or_kill_group(process, timeout=5)

        assert time.monotonic() - started < 1
        killpg.assert_called_once_with(4242, signal.SIGKILL)
        # A reap timeout would be a new TimeoutError with no message.
        if error is asyncio.TimeoutError:
            assert str(raised.value) == "original"

    async def test_a_process_that_finishes_in_time_is_not_killed(self, killpg):
        process = FakeProcess(0, b"out", b"err")

        result = await tools._communicate_or_kill_group(process, timeout=5)

        assert result == (b"out", b"err")
        killpg.assert_not_called()


class TestEnvironment:
    async def test_anthropic_api_key_stripped(self, spawn, project, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")

        env = await child_env(spawn, project)

        assert "ANTHROPIC_API_KEY" not in env
        assert os.environ["ANTHROPIC_API_KEY"] == "secret"

    async def test_secret_vars_stripped_by_exact_name(
        self, spawn, project, monkeypatch
    ):
        assert tools._SECRET_VARS == ("GOOGLE_API_KEY",)
        for name in ("GOOGLE_API_KEY", "GOOGLE_CLOUD_PROJECT", "GOOGLE_API_KEY_X"):
            monkeypatch.setenv(name, f"value-{name}")

        env = await child_env(spawn, project)

        assert "GOOGLE_API_KEY" not in env
        assert env["GOOGLE_CLOUD_PROJECT"] == "value-GOOGLE_CLOUD_PROJECT"
        assert env["GOOGLE_API_KEY_X"] == "value-GOOGLE_API_KEY_X"
        assert os.environ["GOOGLE_API_KEY"] == "value-GOOGLE_API_KEY"

    async def test_host_project_root_stripped(self, spawn, project, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/framework")

        env = await child_env(spawn, project)

        assert "HOST_PROJECT_ROOT" not in env
        assert os.environ["HOST_PROJECT_ROOT"] == "/framework"

    async def test_compose_prefix_stripped(self, spawn, project, monkeypatch):
        assert tools._COMPOSE_PREFIX == "COMPOSE_"
        stripped = [
            "COMPOSE_PROJECT_NAME",
            "COMPOSE_FILE",
            "COMPOSE_PROFILES",
            "COMPOSE_ENV_FILES",
            "COMPOSE_X",
        ]
        kept = [
            "COMPOSEX",
            "DOCKER_COMPOSE_X",
            "MY_COMPOSE_PROJECT_NAME",
            "compose_project_name",
        ]
        for name in stripped + kept:
            monkeypatch.setenv(name, "v")

        env = await child_env(spawn, project)

        assert not set(stripped) & env.keys()
        assert {name: env.get(name) for name in kept} == dict.fromkeys(kept, "v")
        assert all(os.environ[name] == "v" for name in stripped)

    async def test_dead_otel_vars_are_not_injected(
        self, spawn, project, monkeypatch
    ):
        for name in tools._DEAD_OTEL_VARS:
            monkeypatch.delenv(name, raising=False)

        env = await child_env(spawn, project)

        assert not set(tools._DEAD_OTEL_VARS) & env.keys()

    async def test_dead_otel_vars_are_scrubbed_when_exported(
        self, spawn, project, monkeypatch
    ):
        for name in tools._DEAD_OTEL_VARS:
            monkeypatch.setenv(name, "1")

        env = await child_env(spawn, project)

        for name in tools._DEAD_OTEL_VARS:
            assert name not in env, name

    def test_dead_otel_vars_value(self):
        assert tools._DEAD_OTEL_VARS == (
            "CLAUDE_CODE_ENABLE_TELEMETRY",
            "OTEL_LOGS_EXPORTER",
            "OTEL_EXPORTER_OTLP_PROTOCOL",
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
            "OTEL_EXPORTER_OTLP_HEADERS",
            "OTEL_LOGS_EXPORT_INTERVAL",
            "OTEL_LOG_USER_PROMPTS",
        )

    async def test_calling_session_vars_stripped(
        self, spawn, project, monkeypatch
    ):
        stripped = [
            "DELTA_SHELL_GUARD",
            "CLAUDECODE",
            "CLAUDE_PID",
            "CLAUDE_EFFORT",
            "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_CODE_MESSAGING_TOKEN",
            "CLAUDE_CODE_SESSION_TOKEN",
            "CLAUDE_CODE_ENTRYPOINT",
        ]
        kept = ["CLAUDE_API_KEY", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN"]
        for name in stripped + kept:
            monkeypatch.setenv(name, "v")

        env = await child_env(spawn, project)

        assert not set(stripped) & env.keys()
        assert {name: env.get(name) for name in kept} == dict.fromkeys(kept, "v")

    async def test_tracing_vars_stripped(self, spawn, project, monkeypatch):
        assert tools._TRACING_VARS == (
            "TRACE_TO_LANGSMITH",
            "CC_LANGSMITH_API_KEY",
            "CC_LANGSMITH_PROJECT",
        )
        for name in (*tools._TRACING_VARS, "PASSTHROUGH_PROBE"):
            monkeypatch.setenv(name, "probe")

        env = await child_env(spawn, project)

        assert not set(tools._TRACING_VARS) & env.keys()
        assert env["PASSTHROUGH_PROBE"] == "probe"

    @pytest.mark.parametrize("exported", [None, "0"])
    async def test_foreman_session_is_marked(
        self, spawn, project, monkeypatch, exported
    ):
        assert tools._FOREMAN_SESSION_VAR == "DELTA_FOREMAN_SESSION"
        if exported is None:
            monkeypatch.delenv("DELTA_FOREMAN_SESSION", raising=False)
        else:
            monkeypatch.setenv("DELTA_FOREMAN_SESSION", exported)

        env = await child_env(spawn, project)

        assert env["DELTA_FOREMAN_SESSION"] == "1"
        assert os.environ.get("DELTA_FOREMAN_SESSION") == exported


class TestCoderTmpdir:
    @staticmethod
    def expected(root, project_path):
        slug = re.sub(r"[^A-Za-z0-9]", "-", str(project_path.resolve()))
        return root / f"dl{slug}"

    def test_constants_and_slug(self, monkeypatch):
        assert REAL_TMPDIR_ROOT == "/tmp"
        assert tools._CODER_TMPDIR_PREFIX == "dl"
        monkeypatch.setattr(tools, "_CODER_TMPDIR_ROOT", REAL_TMPDIR_ROOT)

        assert tools._coder_tmpdir("/Users/a b/my_proj.v2/data/x-56-1") == Path(
            "/tmp/dl-Users-a-b-my-proj-v2-data-x-56-1"
        )

    async def test_child_gets_its_own_directory(
        self, spawn, tmp_path, monkeypatch
    ):
        root = tmp_path / "scratch"
        first = tmp_path / "my_proj.v2"
        second = tmp_path / "other"
        first.mkdir()
        second.mkdir()
        monkeypatch.setenv("TMPDIR", "/tmp")

        env = await child_env(spawn, first)
        directory = Path(env["TMPDIR"])

        assert env["TMPDIR"] == str(self.expected(root, first))
        assert directory.is_dir()
        assert os.environ["TMPDIR"] == "/tmp"
        git_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        git = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=directory,
            env={**git_env, "LC_ALL": "C"},
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert git.returncode != 0
        assert "not a git repository" in git.stderr

        (directory / "note").write_text("kept", encoding="utf-8")
        await child_env(spawn, first)
        assert (directory / "note").read_text(encoding="utf-8") == "kept"

        env = await child_env(spawn, second)
        assert env["TMPDIR"] == str(self.expected(root, second))
        assert env["TMPDIR"] != str(directory)

    async def test_relative_project_path_uses_the_resolved_path(
        self, spawn, tmp_path, monkeypatch
    ):
        (tmp_path / "rel.proj").mkdir()
        monkeypatch.chdir(tmp_path)

        await invoke_claude_cli("p", "rel.proj")

        directory = self.expected(tmp_path / "scratch", tmp_path / "rel.proj")
        assert spawn.kwargs["env"]["TMPDIR"] == str(directory)
        assert directory.is_dir()

    async def test_missing_project_gets_no_directory(self, spawn, tmp_path):
        missing = tmp_path / "missing"

        await invoke_claude_cli("p", str(missing))

        directory = self.expected(tmp_path / "scratch", missing)
        assert spawn.kwargs["env"]["TMPDIR"] == str(directory)
        assert not directory.exists()


def test_tools_are_exported_from_app_core():
    assert app.core.execute_command_in_container is tools.execute_command_in_container
    assert app.core.invoke_claude_cli is tools.invoke_claude_cli


def test_tools_defines_no_logger():
    assert not any(
        isinstance(value, logging.Logger) for value in vars(tools).values()
    )
