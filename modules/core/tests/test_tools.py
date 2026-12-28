"""Execution tools: process-group discipline, argv, environment and decoding."""

import asyncio
import inspect
import os
import re
import shlex
import signal
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app.core import tools
from app.core.tools import execute_command_in_container, invoke_claude_cli


class FakeProcess:
    """A finished process with fixed output."""

    pid = 4242

    def __init__(self, returncode=0, stdout=b"", stderr=b""):
        self.returncode = returncode
        self._output = (stdout, stderr)

    async def communicate(self):
        return self._output

    async def wait(self):
        return self.returncode


@pytest.fixture
def spawn(monkeypatch):
    mock = AsyncMock(return_value=FakeProcess())
    monkeypatch.setattr(tools.asyncio, "create_subprocess_exec", mock)
    return mock


@pytest.fixture
def coder_root(tmp_path, monkeypatch):
    """Keep the coder temporary directories out of the real /tmp."""
    root = tmp_path / "coder-root"
    root.mkdir()
    monkeypatch.setattr(tools, "_CODER_TMPDIR_ROOT", str(root))
    return root


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "project"
    path.mkdir()
    return str(path)


def _write_executable(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def _hanging_script(path: Path, pid_file: Path) -> Path:
    """A child that waits while a background grandchild holds its stdout and stderr."""
    target = shlex.quote(str(pid_file))
    return _write_executable(
        path,
        "sleep 30 &\n"
        f'echo "$$ $!" > {target}.tmp\n'
        f"mv {target}.tmp {target}\n"
        "sleep 30\n",
    )


def _is_dead(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (ProcessLookupError, FileNotFoundError):
        return True
    return stat.rpartition(")")[2].split()[0] == "Z"


async def _wait_until(condition, seconds=2.0) -> bool:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.01)
    return True


def _kill_leftovers(pid_file: Path) -> None:
    if not pid_file.is_file():
        return
    for pid in map(int, pid_file.read_text(encoding="utf-8").split()):
        if not _is_dead(pid):
            os.kill(pid, signal.SIGKILL)


@pytest.mark.usefixtures("coder_root")
class TestProcessGroupDiscipline:
    async def test_a_cli_hang_held_by_a_grandchild_is_bounded(self, tmp_path, project):
        pid_file = tmp_path / "pids"
        script = _hanging_script(tmp_path / "claude", pid_file)
        try:
            started = time.monotonic()
            with pytest.raises(asyncio.TimeoutError):
                await invoke_claude_cli("x", project, claude_cli_path=str(script), timeout=0.3)
            assert time.monotonic() - started < 0.3 + tools._REAP_TIMEOUT_SECONDS

            grandchild = int(pid_file.read_text(encoding="utf-8").split()[1])
            assert await _wait_until(lambda: _is_dead(grandchild))
        finally:
            _kill_leftovers(pid_file)
            await asyncio.sleep(0.2)

    async def test_a_container_command_hang_held_by_a_grandchild_is_bounded(
        self, tmp_path, monkeypatch
    ):
        pid_file = tmp_path / "pids"
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _hanging_script(bin_dir / "docker", pid_file)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
        try:
            started = time.monotonic()
            with pytest.raises(asyncio.TimeoutError):
                await execute_command_in_container("box", "x", timeout=0.3)
            assert time.monotonic() - started < 0.3 + tools._REAP_TIMEOUT_SECONDS

            grandchild = int(pid_file.read_text(encoding="utf-8").split()[1])
            assert await _wait_until(lambda: _is_dead(grandchild))
        finally:
            _kill_leftovers(pid_file)
            await asyncio.sleep(0.2)

    async def test_cancelling_the_cli_kills_its_process_group(self, tmp_path, project):
        pid_file = tmp_path / "pids"
        script = _hanging_script(tmp_path / "claude", pid_file)
        task = asyncio.create_task(
            invoke_claude_cli("x", project, claude_cli_path=str(script), timeout=15)
        )
        try:
            assert await _wait_until(pid_file.is_file)
            child, grandchild = map(int, pid_file.read_text(encoding="utf-8").split())
            assert not _is_dead(child)
            assert not _is_dead(grandchild)

            started = time.monotonic()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert time.monotonic() - started < tools._REAP_TIMEOUT_SECONDS

            assert await _wait_until(lambda: _is_dead(child))
            assert await _wait_until(lambda: _is_dead(grandchild))
        finally:
            _kill_leftovers(pid_file)
            await asyncio.sleep(0.2)

    async def test_both_wrappers_start_the_child_in_its_own_session(self, spawn, project):
        await invoke_claude_cli("x", project, timeout=5)
        await execute_command_in_container("box", "x")

        assert spawn.await_count == 2
        for call in spawn.await_args_list:
            assert call.kwargs["start_new_session"] is True
            assert call.kwargs["stdin"] == asyncio.subprocess.DEVNULL
            assert call.kwargs["stdout"] == asyncio.subprocess.PIPE
            assert call.kwargs["stderr"] == asyncio.subprocess.PIPE
            assert "shell" not in call.kwargs


async def _never_returns():
    await asyncio.Event().wait()


class TestCommunicateOrKillGroup:
    @pytest.fixture
    def killpg(self, monkeypatch):
        mock = Mock()
        monkeypatch.setattr(tools.os, "killpg", mock)
        return mock

    @staticmethod
    def _process(error):
        process = Mock(pid=4242)
        process.communicate = AsyncMock(side_effect=error)
        process.wait = AsyncMock()
        return process

    @staticmethod
    async def _settle(process):
        """Run the helper, failing the test if it does not finish promptly."""
        task = asyncio.create_task(tools._communicate_or_kill_group(process, timeout=None))
        done, _ = await asyncio.wait({task}, timeout=2)
        if not done:
            task.cancel()
            pytest.fail("the reap was not bounded")
        return task

    async def test_a_vanished_group_still_reaps_and_re_raises(self, killpg):
        killpg.side_effect = ProcessLookupError
        error = asyncio.TimeoutError("communicate")
        process = self._process(error)

        task = await self._settle(process)

        with pytest.raises(asyncio.TimeoutError):
            task.result()
        killpg.assert_called_once_with(process.pid, signal.SIGKILL)
        process.wait.assert_awaited_once()

    async def test_a_hung_reap_re_raises_the_timeout(self, killpg, monkeypatch):
        monkeypatch.setattr(tools, "_REAP_TIMEOUT_SECONDS", 0.05)
        process = self._process(asyncio.TimeoutError("communicate"))
        process.wait = _never_returns

        task = await self._settle(process)

        with pytest.raises(asyncio.TimeoutError):
            task.result()

    async def test_a_hung_reap_does_not_replace_the_cancellation(self, killpg, monkeypatch):
        monkeypatch.setattr(tools, "_REAP_TIMEOUT_SECONDS", 0.05)
        process = self._process(asyncio.CancelledError())
        process.wait = _never_returns

        task = await self._settle(process)

        with pytest.raises(asyncio.CancelledError):
            task.result()
        killpg.assert_called_once_with(process.pid, signal.SIGKILL)


def test_reap_timeout_value():
    assert tools._REAP_TIMEOUT_SECONDS == 2


def test_container_timeout_default():
    signature = inspect.signature(execute_command_in_container)

    assert signature.parameters["timeout"].default == 300


@pytest.mark.parametrize(
    ("stdout", "stderr"),
    [(b"ok", b"\xff"), (b"\xff\xfe", b"")],
    ids=["bad-stderr", "bad-stdout"],
)
@pytest.mark.usefixtures("coder_root")
class TestStrictDecoding:
    async def test_cli(self, spawn, project, stdout, stderr):
        spawn.return_value = FakeProcess(stdout=stdout, stderr=stderr)

        with pytest.raises(UnicodeDecodeError):
            await invoke_claude_cli("x", project, timeout=5)

    async def test_container(self, spawn, stdout, stderr):
        spawn.return_value = FakeProcess(stdout=stdout, stderr=stderr)

        with pytest.raises(UnicodeDecodeError):
            await execute_command_in_container("box", "x")


class TestContainerCommand:
    @pytest.mark.parametrize(
        ("workdir", "flags"),
        [(None, []), ("/app", ["-w", "/app"]), ("", ["-w", ""])],
    )
    async def test_argv(self, spawn, workdir, flags):
        await execute_command_in_container("box", "echo a && echo b", workdir=workdir)

        assert list(spawn.await_args.args) == [
            "docker", "exec", *flags, "box", "sh", "-c", "echo a && echo b"
        ]

    async def test_returns_exit_code_and_decoded_streams(self, spawn):
        spawn.return_value = FakeProcess(returncode=3, stdout=b"o", stderr=b"e")

        assert await execute_command_in_container("box", "x") == (3, "o", "e")

    async def test_forwards_the_timeout_by_keyword(self, spawn, monkeypatch):
        communicate = AsyncMock(return_value=(b"", b""))
        monkeypatch.setattr(tools, "_communicate_or_kill_group", communicate)

        await execute_command_in_container("box", "x", timeout=7)

        assert communicate.await_args.kwargs["timeout"] == 7


@pytest.mark.usefixtures("coder_root")
class TestCliInvocation:
    BASE = ["claude", "-p", "do it", "--dangerously-skip-permissions"]

    async def test_bare_argv_and_working_directory(self, spawn, project):
        await invoke_claude_cli("do it", project, timeout=5)

        assert list(spawn.await_args.args) == self.BASE
        assert spawn.await_args.kwargs["cwd"] == project

    @pytest.mark.parametrize("model", ["some-model", ""])
    async def test_model_uses_the_long_flag(self, spawn, project, model):
        await invoke_claude_cli("do it", project, model=model, timeout=5)

        assert list(spawn.await_args.args) == [*self.BASE, "--model", model]

    async def test_effort_follows_the_model(self, spawn, project):
        await invoke_claude_cli("do it", project, model="m", effort="high", timeout=5)

        assert list(spawn.await_args.args) == [*self.BASE, "--model", "m", "--effort", "high"]

    async def test_effort_none_omits_the_flag(self, spawn, project):
        await invoke_claude_cli("do it", project, model="m", effort=None, timeout=5)

        assert "--effort" not in spawn.await_args.args

    async def test_persona_file_appends_content(self, spawn, project, tmp_path):
        persona = tmp_path / "persona.md"
        text = "Be exact \N{EM DASH} always.\n"
        persona.write_text(text, encoding="utf-8")

        await invoke_claude_cli(
            "do it", project, model="m", effort="low", persona_file=str(persona), timeout=5
        )

        assert list(spawn.await_args.args) == [
            *self.BASE, "--model", "m", "--effort", "low", "--append-system-prompt", text
        ]

    async def test_missing_persona_raises_before_spawn(self, spawn, project, tmp_path):
        missing = str(tmp_path / "absent.md")

        with pytest.raises(FileNotFoundError) as raised:
            await invoke_claude_cli("do it", project, persona_file=missing, timeout=5)

        assert str(raised.value) == f"coding-agent persona not found: {missing}"
        spawn.assert_not_awaited()

    async def test_directory_persona_raises_before_spawn(self, spawn, project, tmp_path):
        with pytest.raises(FileNotFoundError) as raised:
            await invoke_claude_cli("do it", project, persona_file=str(tmp_path), timeout=5)

        assert str(raised.value) == f"coding-agent persona not found: {tmp_path}"
        spawn.assert_not_awaited()

    async def test_persona_none_omits_flag(self, spawn, project):
        await invoke_claude_cli("do it", project, persona_file=None, timeout=5)

        assert "--append-system-prompt" not in spawn.await_args.args

    async def test_exit_code_and_streams_are_preserved(self, spawn, project):
        spawn.return_value = FakeProcess(returncode=1, stdout=b"o", stderr=b"e")

        assert await invoke_claude_cli("do it", project, timeout=5) == (1, "o", "e")

    @pytest.mark.parametrize(("given", "expected"), [(None, 1234), (7, 7)])
    async def test_timeout_resolution(self, spawn, project, monkeypatch, given, expected):
        communicate = AsyncMock(return_value=(b"", b""))
        monkeypatch.setattr(tools, "_communicate_or_kill_group", communicate)
        monkeypatch.setattr("app.core.tools.get_foreman_timeout", lambda: 1234)

        await invoke_claude_cli("do it", project, timeout=given)

        assert communicate.await_args.kwargs["timeout"] == expected


@pytest.mark.usefixtures("coder_root")
class TestEnvironment:
    @pytest.fixture
    def child_env(self, spawn, project):
        async def run():
            before = dict(os.environ)
            await invoke_claude_cli("x", project, timeout=5)
            assert dict(os.environ) == before
            return spawn.await_args.kwargs["env"]

        return run

    @pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "HOST_PROJECT_ROOT"])
    async def test_named_variable_is_stripped(self, child_env, monkeypatch, name):
        monkeypatch.setenv(name, "value")

        assert name not in await child_env()

    async def test_compose_variables_are_stripped_by_exact_prefix(self, child_env, monkeypatch):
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
            monkeypatch.setenv(name, "value")

        env = await child_env()

        assert not set(stripped) & set(env)
        assert all(env[name] == "value" for name in kept)
        assert tools._COMPOSE_PREFIX == "COMPOSE_"

    def test_dead_otel_variable_list(self):
        assert tools._DEAD_OTEL_VARS == (
            "CLAUDE_CODE_ENABLE_TELEMETRY",
            "OTEL_LOGS_EXPORTER",
            "OTEL_EXPORTER_OTLP_PROTOCOL",
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
            "OTEL_EXPORTER_OTLP_HEADERS",
            "OTEL_LOGS_EXPORT_INTERVAL",
            "OTEL_LOG_USER_PROMPTS",
        )

    async def test_dead_otel_variables_are_not_injected(self, child_env, monkeypatch):
        for name in tools._DEAD_OTEL_VARS:
            monkeypatch.delenv(name, raising=False)

        assert not set(tools._DEAD_OTEL_VARS) & set(await child_env())

    async def test_exported_dead_otel_variables_are_scrubbed(self, child_env, monkeypatch):
        for name in tools._DEAD_OTEL_VARS:
            monkeypatch.setenv(name, "1")

        assert not set(tools._DEAD_OTEL_VARS) & set(await child_env())

    async def test_calling_session_variables_are_scrubbed(self, child_env, monkeypatch):
        stripped = [
            "DELTA_SHELL_GUARD",
            "CLAUDECODE",
            "CLAUDE_PID",
            "CLAUDE_EFFORT",
            "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_CODE_ACCESS_TOKEN",
            "CLAUDE_CODE_ENTRYPOINT",
        ]
        kept = ["CLAUDE_API_KEY", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN"]
        for name in stripped + kept:
            monkeypatch.setenv(name, "value")

        env = await child_env()

        assert not set(stripped) & set(env)
        assert all(env[name] == "value" for name in kept)

    async def test_tracing_variables_are_scrubbed(self, child_env, monkeypatch):
        assert tools._TRACING_VARS == (
            "TRACE_TO_LANGSMITH",
            "CC_LANGSMITH_API_KEY",
            "CC_LANGSMITH_PROJECT",
        )
        for name in (*tools._TRACING_VARS, "GOOGLE_API_KEY"):
            monkeypatch.setenv(name, "value")

        env = await child_env()

        assert not set(tools._TRACING_VARS) & set(env)
        assert env["GOOGLE_API_KEY"] == "value"

    @pytest.mark.parametrize("exported", [None, "0"])
    async def test_foreman_session_is_marked(self, child_env, monkeypatch, exported):
        assert tools._FOREMAN_SESSION_VAR == "DELTA_FOREMAN_SESSION"
        if exported is None:
            monkeypatch.delenv("DELTA_FOREMAN_SESSION", raising=False)
        else:
            monkeypatch.setenv("DELTA_FOREMAN_SESSION", exported)

        assert (await child_env())["DELTA_FOREMAN_SESSION"] == "1"


def _expected_tmpdir(root: Path, project_path: Path) -> Path:
    return root / ("dl" + re.sub(r"[^A-Za-z0-9]", "-", str(project_path.resolve())))


class TestCoderTmpdir:
    def test_path_from_a_project_path(self):
        assert tools._coder_tmpdir("/Users/a b/my_proj.v2/data/x-56-1") == Path(
            "/tmp/dl-Users-a-b-my-proj-v2-data-x-56-1"
        )

    def test_constants(self):
        assert tools._CODER_TMPDIR_ROOT == "/tmp"
        assert tools._CODER_TMPDIR_PREFIX == "dl"

    async def test_child_gets_its_own_directory_outside_git(
        self, spawn, coder_root, project, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("TMPDIR", "/tmp")
        other = tmp_path / "other"
        other.mkdir()

        await invoke_claude_cli("x", project, timeout=5)
        first = spawn.await_args.kwargs["env"]["TMPDIR"]
        assert first == str(_expected_tmpdir(coder_root, Path(project)))
        assert Path(first).is_dir()

        git = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=first,
            env={"PATH": os.environ["PATH"], "LC_ALL": "C"},
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert git.returncode != 0
        assert "not a git repository" in git.stderr

        kept = Path(first) / "kept.txt"
        kept.write_text("still here", encoding="utf-8")
        await invoke_claude_cli("x", project, timeout=5)
        assert kept.read_text(encoding="utf-8") == "still here"

        await invoke_claude_cli("x", str(other), timeout=5)
        second = spawn.await_args.kwargs["env"]["TMPDIR"]
        assert second != first
        assert Path(second).is_dir()
        assert os.environ["TMPDIR"] == "/tmp"

    async def test_relative_project_path_is_resolved(
        self, spawn, coder_root, project, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)

        await invoke_claude_cli("x", "project", timeout=5)

        expected = _expected_tmpdir(coder_root, Path(project))
        assert spawn.await_args.kwargs["env"]["TMPDIR"] == str(expected)
        assert expected.is_dir()

    async def test_missing_project_gets_no_directory(self, spawn, coder_root, tmp_path):
        await invoke_claude_cli("x", str(tmp_path / "absent"), timeout=5)

        assert list(coder_root.iterdir()) == []
