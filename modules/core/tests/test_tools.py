"""Unit tests for ``app.core.tools``: the container and Claude CLI subprocess wrappers."""

import asyncio
import inspect
import os
import signal
import stat
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import tools
from app.core.tools import (
    _DEAD_OTEL_VARS,
    _REAP_TIMEOUT_SECONDS,
    _TRACING_VARS,
    _communicate_or_kill_group,
    _is_calling_session_var,
    execute_command_in_container,
    invoke_claude_cli,
)

SPAWN = "app.core.tools.asyncio.create_subprocess_exec"


# --------------------------------------------------------------------------- helpers


def _fake_process(
    stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0, pid: int = 4242
) -> MagicMock:
    process = MagicMock()
    process.pid = pid
    process.returncode = returncode
    process.communicate = AsyncMock(return_value=(stdout, stderr))
    process.wait = AsyncMock(return_value=returncode)
    return process


def _spawn_mock(process: MagicMock | None = None) -> AsyncMock:
    return AsyncMock(return_value=process if process is not None else _fake_process())


async def _run_cli(tmp_path: Path, spawn: AsyncMock, **kwargs: object) -> tuple[int, str, str]:
    kwargs.setdefault("timeout", 5)
    with patch(SPAWN, spawn):
        return await invoke_claude_cli("prompt", str(tmp_path), **kwargs)


async def _child_env(tmp_path: Path) -> dict[str, str]:
    spawn = _spawn_mock()
    await _run_cli(tmp_path, spawn)
    return spawn.call_args.kwargs["env"]


def _write_script(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _hanging_script(path: Path, pidfile: Path) -> Path:
    """A shell script whose background grandchild inherits and holds the stdout/stderr pipes."""
    return _write_script(
        path,
        "#!/bin/sh\n"
        f"sleep 60 &\n"
        f'echo $! > "{pidfile}"\n'
        "wait\n",
    )


def _is_dead(pid: int) -> bool:
    """True when ``pid`` no longer exists or is a zombie."""
    try:
        status = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return True
    state = status.rsplit(")", 1)[1].split()[0]
    return state in ("Z", "X")


async def _wait_dead(pid: int, deadline: float = 3.0) -> bool:
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if _is_dead(pid):
            return True
        await asyncio.sleep(0.05)
    return _is_dead(pid)


async def _wait_for_pidfile(pidfile: Path, deadline: float = 3.0) -> int:
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        text = pidfile.read_text().strip() if pidfile.exists() else ""
        if text:
            return int(text)
        await asyncio.sleep(0.02)
    raise AssertionError(f"grandchild pid never written to {pidfile}")


async def _hang_forever() -> None:
    await asyncio.Event().wait()


# --------------------------------------------------------------------------- process groups


class TestProcessGroupDiscipline:
    async def test_a_cli_hang_held_by_a_grandchild_is_bounded(self, tmp_path: Path) -> None:
        pidfile = tmp_path / "grandchild.pid"
        cli = _hanging_script(tmp_path / "fake-claude", pidfile)

        start = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await invoke_claude_cli(
                "prompt", str(tmp_path), claude_cli_path=str(cli), timeout=0.3
            )
        elapsed = time.monotonic() - start

        assert elapsed < 0.3 + _REAP_TIMEOUT_SECONDS
        grandchild = await _wait_for_pidfile(pidfile)
        assert await _wait_dead(grandchild)

    async def test_a_container_command_hang_held_by_a_grandchild_is_bounded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        pidfile = tmp_path / "grandchild.pid"
        _hanging_script(bin_dir / "docker", pidfile)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

        start = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await execute_command_in_container("box", "sleep 60", timeout=0.3)
        elapsed = time.monotonic() - start

        assert elapsed < 0.3 + _REAP_TIMEOUT_SECONDS
        grandchild = await _wait_for_pidfile(pidfile)
        assert await _wait_dead(grandchild)

    async def test_cancelling_the_cli_kills_its_process_group(self, tmp_path: Path) -> None:
        pidfile = tmp_path / "grandchild.pid"
        cli = _hanging_script(tmp_path / "fake-claude", pidfile)

        task = asyncio.create_task(
            invoke_claude_cli("prompt", str(tmp_path), claude_cli_path=str(cli), timeout=30)
        )
        grandchild = await _wait_for_pidfile(pidfile)
        assert not _is_dead(grandchild)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert await _wait_dead(grandchild)

    async def test_both_wrappers_start_the_child_in_its_own_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        probe = (
            f"#!{sys.executable}\n"
            "import os\n"
            "print(os.getpid(), os.getsid(0), os.getpgid(0))\n"
        )
        cli = _write_script(tmp_path / "fake-claude", probe)
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        _write_script(bin_dir / "docker", probe)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

        _, cli_out, _ = await invoke_claude_cli(
            "prompt", str(tmp_path), claude_cli_path=str(cli), timeout=10
        )
        _, docker_out, _ = await execute_command_in_container("box", "true", timeout=10)

        for out in (cli_out, docker_out):
            pid, sid, pgid = (int(field) for field in out.split())
            assert sid == pid
            assert pgid == pid
            assert sid != os.getsid(0)

        cli_spawn = _spawn_mock()
        await _run_cli(tmp_path, cli_spawn)
        docker_spawn = _spawn_mock()
        with patch(SPAWN, docker_spawn):
            await execute_command_in_container("box", "x")
        assert cli_spawn.call_args.kwargs["start_new_session"] is True
        assert docker_spawn.call_args.kwargs["start_new_session"] is True


# --------------------------------------------------------------------------- _communicate_or_kill_group


async def test_timeout_kills_group_once_and_reaps_once_even_when_group_is_gone() -> None:
    process = _fake_process(pid=31337)
    process.communicate = MagicMock(side_effect=lambda: _hang_forever())
    with patch("app.core.tools.os.killpg", side_effect=ProcessLookupError) as killpg:
        with pytest.raises(asyncio.TimeoutError):
            await _communicate_or_kill_group(process, timeout=0.01)

    killpg.assert_called_once_with(31337, signal.SIGKILL)
    process.wait.assert_awaited_once()


async def test_a_reap_that_never_returns_is_bounded() -> None:
    process = _fake_process(pid=31337)
    process.communicate = MagicMock(side_effect=lambda: _hang_forever())
    process.wait = MagicMock(side_effect=lambda: _hang_forever())
    with (
        patch("app.core.tools.os.killpg") as killpg,
        patch.object(tools, "_REAP_TIMEOUT_SECONDS", 0.05),
    ):
        start = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await _communicate_or_kill_group(process, timeout=0.01)
        elapsed = time.monotonic() - start

    assert elapsed < 1.0
    killpg.assert_called_once_with(31337, signal.SIGKILL)


async def test_cancellation_kills_group_and_reraises_cancelled() -> None:
    process = _fake_process(pid=31337)
    process.communicate = MagicMock(side_effect=lambda: _hang_forever())
    with patch("app.core.tools.os.killpg") as killpg:
        task = asyncio.create_task(_communicate_or_kill_group(process, timeout=30))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    killpg.assert_called_once_with(31337, signal.SIGKILL)
    process.wait.assert_awaited_once()


async def test_normal_completion_returns_output_without_killing() -> None:
    process = _fake_process(stdout=b"out", stderr=b"err")
    with patch("app.core.tools.os.killpg") as killpg:
        result = await _communicate_or_kill_group(process, timeout=5)

    assert result == (b"out", b"err")
    killpg.assert_not_called()


# --------------------------------------------------------------------------- constants & signatures


def test_reap_timeout_is_two_seconds() -> None:
    assert _REAP_TIMEOUT_SECONDS == 2


def test_container_command_timeout_defaults_to_300() -> None:
    assert inspect.signature(execute_command_in_container).parameters["timeout"].default == 300


def test_dead_otel_vars_are_exact_and_ordered() -> None:
    assert _DEAD_OTEL_VARS == (
        "CLAUDE_CODE_ENABLE_TELEMETRY",
        "OTEL_LOGS_EXPORTER",
        "OTEL_EXPORTER_OTLP_PROTOCOL",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "OTEL_LOGS_EXPORT_INTERVAL",
        "OTEL_LOG_USER_PROMPTS",
    )


def test_invoke_claude_cli_parameter_order() -> None:
    params = inspect.signature(invoke_claude_cli).parameters
    assert list(params) == [
        "prompt",
        "project_path",
        "claude_cli_path",
        "model",
        "timeout",
        "effort",
        "persona_file",
    ]
    assert params["claude_cli_path"].default == "claude"
    for name in ("model", "timeout", "effort", "persona_file"):
        assert params[name].default is None


def test_tools_module_has_no_logger() -> None:
    assert not hasattr(tools, "logger")
    assert not hasattr(tools, "logging")


def test_is_calling_session_var() -> None:
    for name in ("DELTA_SHELL_GUARD", "CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "CLAUDE_CODE_X"):
        assert _is_calling_session_var(name)
    for name in ("CLAUDE_API_KEY", "CLAUDE_CONFIG_DIR", "CLAUDE_CODEX", "PATH"):
        assert not _is_calling_session_var(name)


# --------------------------------------------------------------------------- exit code & decoding


async def test_cli_exit_code_and_streams_are_returned_verbatim(tmp_path: Path) -> None:
    spawn = _spawn_mock(_fake_process(stdout=b"o", stderr=b"e", returncode=1))
    assert await _run_cli(tmp_path, spawn) == (1, "o", "e")


async def test_container_exit_code_and_streams_are_returned_verbatim() -> None:
    spawn = _spawn_mock(_fake_process(stdout=b"o", stderr=b"e", returncode=3))
    with patch(SPAWN, spawn):
        assert await execute_command_in_container("box", "x") == (3, "o", "e")


async def test_utf8_output_is_decoded(tmp_path: Path) -> None:
    spawn = _spawn_mock(_fake_process(stdout="ü".encode(), stderr="é".encode()))
    assert await _run_cli(tmp_path, spawn) == (0, "ü", "é")


@pytest.mark.parametrize(
    ("stdout", "stderr"),
    [(b"ok", b"\xff"), (b"\xff\xfe", b"")],
    ids=["bad-stderr", "bad-stdout"],
)
async def test_cli_decodes_strictly(tmp_path: Path, stdout: bytes, stderr: bytes) -> None:
    spawn = _spawn_mock(_fake_process(stdout=stdout, stderr=stderr))
    with pytest.raises(UnicodeDecodeError):
        await _run_cli(tmp_path, spawn)


@pytest.mark.parametrize(
    ("stdout", "stderr"),
    [(b"ok", b"\xff"), (b"\xff\xfe", b"")],
    ids=["bad-stderr", "bad-stdout"],
)
async def test_container_command_decodes_strictly(stdout: bytes, stderr: bytes) -> None:
    spawn = _spawn_mock(_fake_process(stdout=stdout, stderr=stderr))
    with patch(SPAWN, spawn), pytest.raises(UnicodeDecodeError):
        await execute_command_in_container("box", "x")


async def test_container_command_forwards_timeout_by_keyword() -> None:
    process = _fake_process()
    reader = AsyncMock(return_value=(b"", b""))
    with patch(SPAWN, _spawn_mock(process)), patch.object(tools, "_communicate_or_kill_group", reader):
        await execute_command_in_container("box", "x", timeout=7)

    reader.assert_awaited_once()
    assert reader.call_args.args == (process,)
    assert reader.call_args.kwargs["timeout"] == 7


async def test_cli_forwards_timeout_by_keyword(tmp_path: Path) -> None:
    process = _fake_process()
    reader = AsyncMock(return_value=(b"", b""))
    with patch.object(tools, "_communicate_or_kill_group", reader):
        await _run_cli(tmp_path, _spawn_mock(process), timeout=11)

    assert reader.call_args.args == (process,)
    assert reader.call_args.kwargs["timeout"] == 11


async def test_cli_timeout_none_resolves_from_foreman_timeout(tmp_path: Path) -> None:
    reader = AsyncMock(return_value=(b"", b""))
    with (
        patch("app.core.tools.get_foreman_timeout", return_value=123) as resolver,
        patch.object(tools, "_communicate_or_kill_group", reader),
        patch(SPAWN, _spawn_mock()),
    ):
        await invoke_claude_cli("prompt", str(tmp_path))

    resolver.assert_called_once_with()
    assert reader.call_args.kwargs["timeout"] == 123


async def test_cli_invalid_foreman_timeout_fails_loud_before_spawn(tmp_path: Path) -> None:
    spawn = _spawn_mock()
    with (
        patch("app.core.tools.get_foreman_timeout", side_effect=ValueError("bad timeout")),
        patch(SPAWN, spawn),
        pytest.raises(ValueError, match="bad timeout"),
    ):
        await invoke_claude_cli("prompt", str(tmp_path))
    spawn.assert_not_awaited()


# --------------------------------------------------------------------------- container argv


async def test_container_argv_with_workdir() -> None:
    spawn = _spawn_mock()
    with patch(SPAWN, spawn):
        await execute_command_in_container("box", "echo hi", workdir="/work")

    assert list(spawn.call_args.args) == [
        "docker", "exec", "-w", "/work", "box", "sh", "-c", "echo hi"
    ]
    assert spawn.call_args.kwargs["stdin"] == asyncio.subprocess.DEVNULL
    assert spawn.call_args.kwargs["stdout"] == asyncio.subprocess.PIPE
    assert spawn.call_args.kwargs["stderr"] == asyncio.subprocess.PIPE
    assert "shell" not in spawn.call_args.kwargs


async def test_container_argv_without_workdir() -> None:
    spawn = _spawn_mock()
    with patch(SPAWN, spawn):
        await execute_command_in_container("box", "echo hi")

    args = list(spawn.call_args.args)
    assert args == ["docker", "exec", "box", "sh", "-c", "echo hi"]
    assert "-t" not in args


async def test_container_empty_workdir_is_passed_through() -> None:
    spawn = _spawn_mock()
    with patch(SPAWN, spawn):
        await execute_command_in_container("box", "echo hi", workdir="")

    assert list(spawn.call_args.args) == ["docker", "exec", "-w", "", "box", "sh", "-c", "echo hi"]


# --------------------------------------------------------------------------- CLI argv & persona


async def test_cli_base_argv_and_spawn_kwargs(tmp_path: Path) -> None:
    spawn = _spawn_mock()
    await _run_cli(tmp_path, spawn, claude_cli_path="/opt/claude")

    args = list(spawn.call_args.args)
    assert args == ["/opt/claude", "-p", "prompt", "--dangerously-skip-permissions"]
    assert args[3] == "--dangerously-skip-permissions"
    kwargs = spawn.call_args.kwargs
    assert kwargs["cwd"] == str(tmp_path)
    assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
    assert kwargs["stdout"] == asyncio.subprocess.PIPE
    assert kwargs["stderr"] == asyncio.subprocess.PIPE


async def test_model_uses_long_form_flag(tmp_path: Path) -> None:
    spawn = _spawn_mock()
    await _run_cli(tmp_path, spawn, model="claude-test-model")

    args = list(spawn.call_args.args)
    assert args[3] == "--dangerously-skip-permissions"
    assert args[4:6] == ["--model", "claude-test-model"]
    assert "-m" not in args
    assert not any(arg.startswith("--model=") for arg in args)


async def test_model_none_omits_flag(tmp_path: Path) -> None:
    spawn = _spawn_mock()
    await _run_cli(tmp_path, spawn)
    assert "--model" not in spawn.call_args.args


async def test_effort_follows_model_pair(tmp_path: Path) -> None:
    spawn = _spawn_mock()
    await _run_cli(tmp_path, spawn, model="m1", effort="high")

    args = list(spawn.call_args.args)
    model_index = args.index("--model")
    assert args[model_index : model_index + 4] == ["--model", "m1", "--effort", "high"]


async def test_effort_none_omits_flag(tmp_path: Path) -> None:
    spawn = _spawn_mock()
    await _run_cli(tmp_path, spawn, model="m1")
    assert "--effort" not in spawn.call_args.args


async def test_persona_file_appends_content(tmp_path: Path) -> None:
    persona = tmp_path / "PERSONA.md"
    content = "# Persona\nYou are the coding agent — ü.\n"
    persona.write_text(content, encoding="utf-8")
    spawn = _spawn_mock()

    await _run_cli(tmp_path, spawn, model="m1", effort="high", persona_file=str(persona))

    assert list(spawn.call_args.args) == [
        "claude",
        "-p",
        "prompt",
        "--dangerously-skip-permissions",
        "--model",
        "m1",
        "--effort",
        "high",
        "--append-system-prompt",
        content,
    ]


async def test_missing_persona_raises_before_spawn(tmp_path: Path) -> None:
    missing = tmp_path / "absent.md"
    spawn = _spawn_mock()
    with pytest.raises(FileNotFoundError) as excinfo:
        await _run_cli(tmp_path, spawn, persona_file=str(missing))

    assert str(excinfo.value) == f"coding-agent persona not found: {missing}"
    spawn.assert_not_awaited()


async def test_directory_persona_raises_before_spawn(tmp_path: Path) -> None:
    spawn = _spawn_mock()
    with pytest.raises(FileNotFoundError) as excinfo:
        await _run_cli(tmp_path, spawn, persona_file=str(tmp_path))

    assert str(excinfo.value) == f"coding-agent persona not found: {tmp_path}"
    spawn.assert_not_awaited()


async def test_persona_none_omits_flag(tmp_path: Path) -> None:
    spawn = _spawn_mock()
    await _run_cli(tmp_path, spawn, model="m1", effort="high", persona_file=None)
    assert "--append-system-prompt" not in spawn.call_args.args


# --------------------------------------------------------------------------- environment


async def test_calling_session_vars_are_scrubbed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scrubbed = [
        "DELTA_SHELL_GUARD",
        "CLAUDECODE",
        "CLAUDE_PID",
        "CLAUDE_EFFORT",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_SSE_PORT",
        "CLAUDE_CODE_SESSION_ID",
    ]
    for name in scrubbed:
        monkeypatch.setenv(name, "parent")
    monkeypatch.setenv("CLAUDE_API_KEY", "keep-key")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/keep/config")
    before = dict(os.environ)

    env = await _child_env(tmp_path)

    for name in scrubbed:
        assert name not in env
    assert env["CLAUDE_API_KEY"] == "keep-key"
    assert env["CLAUDE_CONFIG_DIR"] == "/keep/config"
    assert dict(os.environ) == before


async def test_tracing_vars_are_scrubbed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_API_KEY", "google-value")
    for name in _TRACING_VARS:
        monkeypatch.setenv(name, "trace")
    before = dict(os.environ)

    env = await _child_env(tmp_path)

    for name in ("TRACE_TO_LANGSMITH", "CC_LANGSMITH_API_KEY", "CC_LANGSMITH_PROJECT"):
        assert name not in env
    assert env["GOOGLE_API_KEY"] == "google-value"
    assert dict(os.environ) == before


async def test_tracing_vars_are_not_injected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in _TRACING_VARS:
        monkeypatch.delenv(name, raising=False)

    env = await _child_env(tmp_path)

    for name in _TRACING_VARS:
        assert name not in env


@pytest.mark.parametrize("parent_value", [None, "0"], ids=["unset", "zero"])
async def test_foreman_session_marker_is_injected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parent_value: str | None
) -> None:
    if parent_value is None:
        monkeypatch.delenv("DELTA_FOREMAN_SESSION", raising=False)
    else:
        monkeypatch.setenv("DELTA_FOREMAN_SESSION", parent_value)
    before = dict(os.environ)

    env = await _child_env(tmp_path)

    assert env["DELTA_FOREMAN_SESSION"] == "1"
    assert os.environ.get("DELTA_FOREMAN_SESSION") == parent_value
    assert dict(os.environ) == before


async def test_host_project_root_is_stripped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOST_PROJECT_ROOT", "/host/framework")
    before = dict(os.environ)

    env = await _child_env(tmp_path)

    assert "HOST_PROJECT_ROOT" not in env
    assert os.environ["HOST_PROJECT_ROOT"] == "/host/framework"
    assert dict(os.environ) == before


async def test_anthropic_api_key_is_stripped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-parent")
    before = dict(os.environ)

    env = await _child_env(tmp_path)

    assert "ANTHROPIC_API_KEY" not in env
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant-parent"
    assert dict(os.environ) == before


async def test_dead_otel_vars_are_not_injected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in _DEAD_OTEL_VARS:
        monkeypatch.delenv(name, raising=False)

    env = await _child_env(tmp_path)

    for name in _DEAD_OTEL_VARS:
        assert name not in env


async def test_dead_otel_vars_are_scrubbed_when_exported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in _DEAD_OTEL_VARS:
        monkeypatch.setenv(name, "1")
    before = dict(os.environ)

    env = await _child_env(tmp_path)

    for name in _DEAD_OTEL_VARS:
        assert name not in env
    assert dict(os.environ) == before


async def test_unrelated_env_passes_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOME_UNRELATED_VAR", "value")
    env = await _child_env(tmp_path)
    assert env["SOME_UNRELATED_VAR"] == "value"
