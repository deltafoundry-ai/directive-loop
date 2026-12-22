"""Tests for ``app.core.tools``: the two subprocess wrappers.

No test runs a real ``docker`` or ``claude``. The real-subprocess tests use
shell scripts written under ``tmp_path``.
"""
import asyncio
import inspect
import os
import re
import signal
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.core
from app.core import tools
from app.core.tools import execute_command_in_container, invoke_claude_cli

DEAD_OTEL_VARS = (
    "CLAUDE_CODE_ENABLE_TELEMETRY",
    "OTEL_LOGS_EXPORTER",
    "OTEL_EXPORTER_OTLP_PROTOCOL",
    "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_LOGS_EXPORT_INTERVAL",
    "OTEL_LOG_USER_PROMPTS",
)
TRACING_VARS = ("TRACE_TO_LANGSMITH", "CC_LANGSMITH_API_KEY", "CC_LANGSMITH_PROJECT")


class FakeProcess:
    def __init__(self, returncode=0, stdout=b"ok", stderr=b""):
        self.pid = 4321
        self.returncode = returncode
        self.communicate = AsyncMock(return_value=(stdout, stderr))
        self.wait = AsyncMock(return_value=returncode)


@pytest.fixture
def coder_root(tmp_path, monkeypatch):
    """Keep the child temporary directories of a test inside ``tmp_path``."""
    root = tmp_path / "scratch"
    root.mkdir()
    monkeypatch.setattr(tools, "_CODER_TMPDIR_ROOT", str(root))
    return root


@pytest.fixture
def spawn(monkeypatch, coder_root):
    """Replace the spawn with a mock returning a successful fake process."""
    mock = AsyncMock(return_value=FakeProcess())
    monkeypatch.setattr(tools.asyncio, "create_subprocess_exec", mock)
    return mock


async def child_env(spawn, project_path):
    await invoke_claude_cli("p", str(project_path), timeout=5)
    return spawn.call_args.kwargs["env"]


# --- process-group discipline -------------------------------------------------


def write_script(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def hanging_script(path: Path, pid_file: Path, stat_file: Path) -> Path:
    """A child that waits on a background grandchild holding both pipes."""
    return write_script(
        path,
        f"cat /proc/$$/stat > '{stat_file}'\n"
        "sleep 30 &\n"
        f"echo $! > '{pid_file}'\n"
        "wait",
    )


def is_alive(pid: int) -> bool:
    """A zombie counts as dead."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return stat.rsplit(")", 1)[1].split()[0] not in ("Z", "X")


async def wait_until_dead(pid: int) -> bool:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if not is_alive(pid):
            return True
        await asyncio.sleep(0.05)
    return False


async def read_pid(pid_file: Path) -> int:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if pid_file.is_file() and pid_file.read_text().endswith("\n"):
            return int(pid_file.read_text())
        await asyncio.sleep(0.02)
    raise AssertionError("the grandchild never started")


def kill_leftover(pid_file: Path) -> None:
    if pid_file.is_file() and pid_file.read_text().strip():
        pid = int(pid_file.read_text())
        if is_alive(pid):
            os.kill(pid, signal.SIGKILL)


@pytest.fixture
def hang(tmp_path):
    class Hang:
        pid_file = tmp_path / "grandchild.pid"
        stat_file = tmp_path / "child.stat"
        claude = hanging_script(tmp_path / "claude", pid_file, stat_file)
        docker = hanging_script(tmp_path / "docker", pid_file, stat_file)

    yield Hang
    kill_leftover(Hang.pid_file)


class TestProcessGroupDiscipline:
    async def test_a_cli_hang_held_by_a_grandchild_is_bounded(
        self, tmp_path, coder_root, hang
    ):
        started = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await invoke_claude_cli(
                "p", str(tmp_path), claude_cli_path=str(hang.claude), timeout=1
            )

        assert time.monotonic() - started < 1 + tools._REAP_TIMEOUT_SECONDS
        assert await wait_until_dead(await read_pid(hang.pid_file))

    async def test_a_container_command_hang_held_by_a_grandchild_is_bounded(
        self, tmp_path, monkeypatch, hang
    ):
        monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

        started = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await execute_command_in_container("box", "x", timeout=1)

        assert time.monotonic() - started < 1 + tools._REAP_TIMEOUT_SECONDS
        assert await wait_until_dead(await read_pid(hang.pid_file))

    async def test_cancelling_the_cli_kills_its_process_group(
        self, tmp_path, coder_root, hang
    ):
        task = asyncio.create_task(
            invoke_claude_cli(
                "p", str(tmp_path), claude_cli_path=str(hang.claude), timeout=15
            )
        )
        grandchild = await read_pid(hang.pid_file)
        assert is_alive(grandchild)

        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=5)

        assert done
        with pytest.raises(asyncio.CancelledError):
            task.result()
        assert await wait_until_dead(grandchild)

    async def test_both_wrappers_start_the_child_in_its_own_session(
        self, tmp_path, monkeypatch, coder_root, hang
    ):
        monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
        real_spawn = asyncio.create_subprocess_exec
        spawned = []

        async def spy(*args, **kwargs):
            process = await real_spawn(*args, **kwargs)
            spawned.append((process, kwargs))
            return process

        monkeypatch.setattr(tools.asyncio, "create_subprocess_exec", spy)
        calls = (
            lambda: invoke_claude_cli(
                "p", str(tmp_path), claude_cli_path=str(hang.claude), timeout=1
            ),
            lambda: execute_command_in_container("box", "x", timeout=1),
        )

        for call in calls:
            hang.pid_file.unlink(missing_ok=True)
            with pytest.raises(asyncio.TimeoutError):
                await call()
            process, kwargs = spawned[-1]
            assert kwargs["start_new_session"] is True
            assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
            # /proc/<pid>/stat after the name: state ppid pgrp session
            fields = hang.stat_file.read_text().rsplit(")", 1)[1].split()
            assert int(fields[2]) == process.pid
            assert int(fields[3]) == process.pid
            assert await wait_until_dead(await read_pid(hang.pid_file))

        assert len(spawned) == 2

    async def test_timeout_kills_the_group_and_reaps_once(self, monkeypatch):
        killpg = MagicMock(side_effect=ProcessLookupError)
        monkeypatch.setattr(tools.os, "killpg", killpg)
        process = FakeProcess()
        process.communicate = AsyncMock(side_effect=asyncio.TimeoutError)

        with pytest.raises(asyncio.TimeoutError):
            await tools._communicate_or_kill_group(process, timeout=1)

        killpg.assert_called_once_with(process.pid, signal.SIGKILL)
        process.wait.assert_awaited_once()

    @pytest.mark.parametrize("error", [asyncio.TimeoutError, asyncio.CancelledError])
    async def test_a_reap_that_never_returns_is_bounded(self, monkeypatch, error):
        monkeypatch.setattr(tools.os, "killpg", MagicMock())
        monkeypatch.setattr(tools, "_REAP_TIMEOUT_SECONDS", 0.05)
        process = FakeProcess()
        process.communicate = AsyncMock(side_effect=error)

        async def never_returns():
            await asyncio.Event().wait()

        process.wait = never_returns
        task = asyncio.create_task(tools._communicate_or_kill_group(process, timeout=1))
        done, _ = await asyncio.wait({task}, timeout=1)

        assert done
        with pytest.raises(error):
            task.result()

    def test_reap_timeout_value(self):
        assert tools._REAP_TIMEOUT_SECONDS == 2

    def test_container_command_default_timeout(self):
        signature = inspect.signature(execute_command_in_container)

        assert signature.parameters["timeout"].default == 300

    async def test_both_wrappers_pass_the_timeout_by_keyword(
        self, monkeypatch, tmp_path, spawn
    ):
        communicate = AsyncMock(return_value=(b"", b""))
        monkeypatch.setattr(tools, "_communicate_or_kill_group", communicate)

        await execute_command_in_container("box", "x", timeout=7)
        assert communicate.call_args.kwargs["timeout"] == 7

        await invoke_claude_cli("p", str(tmp_path), timeout=9)
        assert communicate.call_args.kwargs["timeout"] == 9


# --- argv and spawn arguments -------------------------------------------------


class TestContainerCommand:
    @pytest.mark.parametrize(
        "workdir, flags",
        [(None, []), ("/work", ["-w", "/work"]), ("", ["-w", ""])],
    )
    async def test_argv(self, spawn, workdir, flags):
        await execute_command_in_container("box", "ls -l | wc", workdir=workdir)

        assert list(spawn.call_args.args) == [
            "docker",
            "exec",
            *flags,
            "box",
            "sh",
            "-c",
            "ls -l | wc",
        ]
        assert spawn.call_args.kwargs == {
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "start_new_session": True,
        }


class TestCliArguments:
    async def test_minimal_argv_and_spawn_arguments(self, spawn, tmp_path):
        await invoke_claude_cli("do it", str(tmp_path), timeout=5)

        argv = list(spawn.call_args.args)
        assert argv == ["claude", "-p", "do it", "--dangerously-skip-permissions"]
        kwargs = spawn.call_args.kwargs
        assert kwargs["cwd"] == str(tmp_path)
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stdout"] == asyncio.subprocess.PIPE
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        assert kwargs["start_new_session"] is True

    async def test_model_uses_the_long_flag(self, spawn, tmp_path):
        await invoke_claude_cli(
            "p", str(tmp_path), claude_cli_path="/bin/c", model="m-1", timeout=5
        )

        assert list(spawn.call_args.args) == [
            "/bin/c",
            "-p",
            "p",
            "--dangerously-skip-permissions",
            "--model",
            "m-1",
        ]
        assert "-m" not in spawn.call_args.args

    async def test_empty_model_passes_through(self, spawn, tmp_path):
        await invoke_claude_cli("p", str(tmp_path), model="", timeout=5)

        assert list(spawn.call_args.args)[4:] == ["--model", ""]

    async def test_effort_follows_the_model(self, spawn, tmp_path):
        await invoke_claude_cli(
            "p", str(tmp_path), model="m", effort="high", timeout=5
        )

        assert list(spawn.call_args.args)[4:] == ["--model", "m", "--effort", "high"]

    async def test_no_effort_omits_the_flag(self, spawn, tmp_path):
        await invoke_claude_cli("p", str(tmp_path), model="m", effort=None, timeout=5)

        assert "--effort" not in spawn.call_args.args

    async def test_no_timeout_takes_the_configured_one(
        self, spawn, tmp_path, monkeypatch
    ):
        configured = MagicMock(return_value=77)
        communicate = AsyncMock(return_value=(b"", b""))
        monkeypatch.setattr(tools, "get_foreman_timeout", configured)
        monkeypatch.setattr(tools, "_communicate_or_kill_group", communicate)

        await invoke_claude_cli("p", str(tmp_path))

        configured.assert_called_once_with()
        assert communicate.call_args.kwargs["timeout"] == 77

    @pytest.mark.parametrize(
        "config", ["defaults: {}\n", "defaults:\n  foreman_timeout: soon\n"]
    )
    async def test_bad_timeout_config_raises_before_spawn(
        self, spawn, tmp_path, monkeypatch, config
    ):
        (tmp_path / "personas").mkdir()
        (tmp_path / "personas" / "workflow.yaml").write_text(config, encoding="utf-8")
        monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))

        with pytest.raises(ValueError, match="foreman_timeout"):
            await invoke_claude_cli("p", str(tmp_path))

        spawn.assert_not_called()


class TestPersonaFile:
    async def test_persona_file_appends_content(self, spawn, tmp_path):
        persona = tmp_path / "persona.md"
        text = "# Persona\nBuild it \N{EM DASH} exactly.\n"
        persona.write_text(text, encoding="utf-8")

        await invoke_claude_cli(
            "p",
            str(tmp_path),
            model="m",
            effort="high",
            persona_file=str(persona),
            timeout=5,
        )

        assert list(spawn.call_args.args)[4:] == [
            "--model",
            "m",
            "--effort",
            "high",
            "--append-system-prompt",
            text,
        ]

    async def test_missing_persona_raises_before_spawn(self, spawn, tmp_path):
        missing = str(tmp_path / "absent.md")

        with pytest.raises(FileNotFoundError) as caught:
            await invoke_claude_cli("p", str(tmp_path), persona_file=missing, timeout=5)

        assert str(caught.value) == f"coding-agent persona not found: {missing}"
        spawn.assert_not_called()

    async def test_directory_persona_raises_before_spawn(self, spawn, tmp_path):
        with pytest.raises(FileNotFoundError) as caught:
            await invoke_claude_cli(
                "p", str(tmp_path), persona_file=str(tmp_path), timeout=5
            )

        assert str(caught.value) == f"coding-agent persona not found: {tmp_path}"
        spawn.assert_not_called()

    async def test_persona_none_omits_flag(self, spawn, tmp_path):
        await invoke_claude_cli("p", str(tmp_path), persona_file=None, timeout=5)

        assert "--append-system-prompt" not in spawn.call_args.args


# --- output -------------------------------------------------------------------


def call_cli(project_path):
    return invoke_claude_cli("p", str(project_path), timeout=5)


def call_container(project_path):
    return execute_command_in_container("box", "x", timeout=5)


class TestOutput:
    @pytest.mark.parametrize("call", [call_cli, call_container])
    @pytest.mark.parametrize(
        "stdout, stderr", [(b"ok", b"\xff"), (b"\xff\xfe", b"")]
    )
    async def test_output_that_is_not_utf8_raises(
        self, spawn, tmp_path, call, stdout, stderr
    ):
        spawn.return_value = FakeProcess(stdout=stdout, stderr=stderr)

        with pytest.raises(UnicodeDecodeError):
            await call(tmp_path)

    @pytest.mark.parametrize("call", [call_cli, call_container])
    async def test_exit_code_and_both_streams_are_returned(self, spawn, tmp_path, call):
        spawn.return_value = FakeProcess(returncode=1, stdout=b"o", stderr=b"e")

        assert await call(tmp_path) == (1, "o", "e")


# --- child environment --------------------------------------------------------


class TestChildEnvironment:
    async def test_anthropic_api_key_stripped(self, spawn, tmp_path, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")

        env = await child_env(spawn, tmp_path)

        assert "ANTHROPIC_API_KEY" not in env
        assert os.environ["ANTHROPIC_API_KEY"] == "secret"

    async def test_host_project_root_stripped(self, spawn, tmp_path, monkeypatch):
        monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/root")

        env = await child_env(spawn, tmp_path)

        assert "HOST_PROJECT_ROOT" not in env
        assert os.environ["HOST_PROJECT_ROOT"] == "/host/root"

    async def test_compose_variables_stripped(self, spawn, tmp_path, monkeypatch):
        stripped = (
            "COMPOSE_PROJECT_NAME",
            "COMPOSE_FILE",
            "COMPOSE_PROFILES",
            "COMPOSE_ENV_FILES",
            "COMPOSE_X",
        )
        kept = (
            "COMPOSEX",
            "DOCKER_COMPOSE_X",
            "MY_COMPOSE_PROJECT_NAME",
            "compose_project_name",
        )
        for name in stripped + kept:
            monkeypatch.setenv(name, "v")
        before = dict(os.environ)

        env = await child_env(spawn, tmp_path)

        assert not set(stripped) & env.keys()
        assert {name: env.get(name) for name in kept} == dict.fromkeys(kept, "v")
        assert dict(os.environ) == before
        assert tools._COMPOSE_PREFIX == "COMPOSE_"

    async def test_calling_session_variables_stripped(
        self, spawn, tmp_path, monkeypatch
    ):
        stripped = (
            "DELTA_SHELL_GUARD",
            "CLAUDECODE",
            "CLAUDE_PID",
            "CLAUDE_EFFORT",
            "CLAUDE_CODE_ENTRYPOINT",
            "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_CODE_SSE_PORT",
        )
        kept = ("CLAUDE_API_KEY", "CLAUDE_CONFIG_DIR")
        for name in stripped + kept:
            monkeypatch.setenv(name, "v")
        before = dict(os.environ)

        env = await child_env(spawn, tmp_path)

        assert not set(stripped) & env.keys()
        assert {name: env.get(name) for name in kept} == dict.fromkeys(kept, "v")
        assert dict(os.environ) == before

    def test_calling_session_constants(self):
        assert tools._SHELL_GUARD_VAR == "DELTA_SHELL_GUARD"
        assert tools._CLAUDE_SESSION_VARS == (
            "CLAUDECODE",
            "CLAUDE_PID",
            "CLAUDE_EFFORT",
        )
        assert tools._CLAUDE_SESSION_PREFIX == "CLAUDE_CODE_"

    def test_dead_otel_constant(self):
        assert tools._DEAD_OTEL_VARS == DEAD_OTEL_VARS

    async def test_dead_otel_variables_are_not_injected(
        self, spawn, tmp_path, monkeypatch
    ):
        for name in DEAD_OTEL_VARS:
            monkeypatch.delenv(name, raising=False)

        env = await child_env(spawn, tmp_path)

        assert not set(DEAD_OTEL_VARS) & env.keys()

    async def test_exported_dead_otel_variables_are_stripped(
        self, spawn, tmp_path, monkeypatch
    ):
        for name in DEAD_OTEL_VARS:
            monkeypatch.setenv(name, "1")

        env = await child_env(spawn, tmp_path)

        assert not set(DEAD_OTEL_VARS) & env.keys()
        assert all(os.environ[name] == "1" for name in DEAD_OTEL_VARS)

    async def test_tracing_variables_stripped(self, spawn, tmp_path, monkeypatch):
        monkeypatch.setenv("GOOGLE_API_KEY", "g-key")
        for name in TRACING_VARS:
            monkeypatch.setenv(name, "v")
        before = dict(os.environ)

        env = await child_env(spawn, tmp_path)

        assert not set(TRACING_VARS) & env.keys()
        assert env["GOOGLE_API_KEY"] == "g-key"
        assert dict(os.environ) == before
        assert tools._TRACING_VARS == TRACING_VARS

    @pytest.mark.parametrize("exported", [None, "0"])
    async def test_child_is_marked_as_a_foreman_session(
        self, spawn, tmp_path, monkeypatch, exported
    ):
        if exported is None:
            monkeypatch.delenv("DELTA_FOREMAN_SESSION", raising=False)
        else:
            monkeypatch.setenv("DELTA_FOREMAN_SESSION", exported)

        env = await child_env(spawn, tmp_path)

        assert env["DELTA_FOREMAN_SESSION"] == "1"
        assert os.environ.get("DELTA_FOREMAN_SESSION") == exported
        assert tools._FOREMAN_SESSION_VAR == "DELTA_FOREMAN_SESSION"


class TestCoderTmpdir:
    def test_constants_and_slug(self):
        assert tools._CODER_TMPDIR_ROOT == "/tmp"
        assert tools._CODER_TMPDIR_PREFIX == "dl"
        assert tools._coder_tmpdir("/Users/a b/my_proj.v2/data/x-56-1") == Path(
            "/tmp/dl-Users-a-b-my-proj-v2-data-x-56-1"
        )

    async def test_directory_is_made_outside_the_project_and_kept(
        self, spawn, coder_root, tmp_path, monkeypatch
    ):
        project = tmp_path / "project"
        other = tmp_path / "other"
        project.mkdir()
        other.mkdir()
        subprocess.run(
            ["git", "init", "--quiet", str(project)], check=True, timeout=10
        )
        monkeypatch.setenv("TMPDIR", "/tmp")

        child_tmp = Path((await child_env(spawn, project))["TMPDIR"])

        assert child_tmp.is_dir()
        assert child_tmp.parent == coder_root
        assert not child_tmp.is_relative_to(project)
        rev_parse = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=child_tmp,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert rev_parse.returncode != 0
        assert "not a git repository" in rev_parse.stderr

        (child_tmp / "note").write_text("kept", encoding="utf-8")
        assert (await child_env(spawn, project))["TMPDIR"] == str(child_tmp)
        assert (child_tmp / "note").read_text(encoding="utf-8") == "kept"

        other_tmp = Path((await child_env(spawn, other))["TMPDIR"])
        assert other_tmp.is_dir()
        assert other_tmp != child_tmp
        assert os.environ["TMPDIR"] == "/tmp"

    async def test_relative_project_path_uses_the_resolved_slug(
        self, spawn, coder_root, tmp_path, monkeypatch
    ):
        (tmp_path / "project").mkdir()
        monkeypatch.chdir(tmp_path)

        env = await child_env(spawn, "project")

        resolved = str((tmp_path / "project").resolve())
        slug = re.sub(r"[^A-Za-z0-9]", "-", resolved)
        assert env["TMPDIR"] == str(coder_root / f"dl{slug}")
        assert Path(env["TMPDIR"]).is_dir()

    async def test_missing_project_gets_no_directory(
        self, spawn, coder_root, tmp_path
    ):
        env = await child_env(spawn, tmp_path / "absent")

        assert Path(env["TMPDIR"]).parent == coder_root
        assert not Path(env["TMPDIR"]).exists()


# --- package exports ----------------------------------------------------------


def test_the_tools_are_exported_from_the_package():
    assert app.core.execute_command_in_container is execute_command_in_container
    assert app.core.invoke_claude_cli is invoke_claude_cli
    assert {"execute_command_in_container", "invoke_claude_cli"} <= set(
        app.core.__all__
    )


def test_no_prior_export_was_removed():
    prior = {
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
    }

    assert prior <= set(app.core.__all__)
    assert all(hasattr(app.core, name) for name in prior)
