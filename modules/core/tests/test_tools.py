import asyncio
import inspect
import os
import signal
import stat
import subprocess
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import tools
from app.core.tools import (
    _communicate_or_kill_group,
    _is_calling_session_var,
    execute_command_in_container,
    invoke_claude_cli,
)


class FakeProcess:
    def __init__(self, stdout=b"", stderr=b"", returncode=0, pid=4242):
        self._out = (stdout, stderr)
        self.returncode = returncode
        self.pid = pid

    async def communicate(self):
        return self._out

    async def wait(self):
        return self.returncode


def _spawn_patch(process):
    """Patch create_subprocess_exec; the returned mock records args and kwargs."""
    return patch.object(
        tools.asyncio, "create_subprocess_exec", AsyncMock(return_value=process)
    )


async def _run_cli(**kwargs):
    kwargs.setdefault("project_path", "/tmp")
    kwargs.setdefault("timeout", 5)
    return await invoke_claude_cli("do it", **kwargs)


# ---------------------------------------------------------------- constants


def test_constants_by_value():
    assert tools._REAP_TIMEOUT_SECONDS == 2
    assert inspect.signature(execute_command_in_container).parameters["timeout"].default == 300
    assert tools._DEAD_OTEL_VARS == (
        "CLAUDE_CODE_ENABLE_TELEMETRY",
        "OTEL_LOGS_EXPORTER",
        "OTEL_EXPORTER_OTLP_PROTOCOL",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "OTEL_LOGS_EXPORT_INTERVAL",
        "OTEL_LOG_USER_PROMPTS",
    )
    assert tools._TRACING_VARS == (
        "TRACE_TO_LANGSMITH",
        "CC_LANGSMITH_API_KEY",
        "CC_LANGSMITH_PROJECT",
    )
    assert tools._FOREMAN_SESSION_VAR == "DELTA_FOREMAN_SESSION"


def test_package_exports_resolve():
    import app.core

    assert app.core.invoke_claude_cli is invoke_claude_cli
    assert app.core.execute_command_in_container is execute_command_in_container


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
def test_is_calling_session_var(name, expected):
    assert _is_calling_session_var(name) is expected


# ---------------------------------------------------------- strict decoding


@pytest.mark.parametrize("out,err", [(b"ok", b"\xff"), (b"\xff\xfe", b"")])
async def test_invalid_utf8_raises_in_both_wrappers(out, err):
    with _spawn_patch(FakeProcess(out, err)):
        with pytest.raises(UnicodeDecodeError):
            await _run_cli()
        with pytest.raises(UnicodeDecodeError):
            await execute_command_in_container("box", "x", timeout=5)


async def test_exit_code_preserved_by_invoke_claude_cli():
    with _spawn_patch(FakeProcess(b"o", b"e", returncode=1)):
        assert await _run_cli() == (1, "o", "e")


async def test_exit_code_preserved_by_container_wrapper():
    with _spawn_patch(FakeProcess(b"o", b"e", returncode=3)):
        assert await execute_command_in_container("box", "x") == (3, "o", "e")


async def test_none_returncode_becomes_zero():
    with _spawn_patch(FakeProcess(b"o", b"e", returncode=None)):
        assert await _run_cli() == (0, "o", "e")
        assert await execute_command_in_container("box", "x") == (0, "o", "e")


# ------------------------------------------------------ timeout forwarding


async def test_container_wrapper_forwards_timeout_keyword():
    with _spawn_patch(FakeProcess(b"", b"")), patch.object(
        tools, "_communicate_or_kill_group", AsyncMock(return_value=(b"", b""))
    ) as comm:
        await execute_command_in_container("box", "x", timeout=7)
    assert comm.call_args.kwargs["timeout"] == 7


async def test_cli_wrapper_forwards_timeout_keyword():
    with _spawn_patch(FakeProcess(b"", b"")), patch.object(
        tools, "_communicate_or_kill_group", AsyncMock(return_value=(b"", b""))
    ) as comm:
        await _run_cli(timeout=9)
    assert comm.call_args.kwargs["timeout"] == 9


async def test_cli_timeout_defaults_from_config():
    with _spawn_patch(FakeProcess(b"", b"")), patch.object(
        tools, "get_foreman_timeout", return_value=123
    ), patch.object(
        tools, "_communicate_or_kill_group", AsyncMock(return_value=(b"", b""))
    ) as comm:
        await invoke_claude_cli("p", "/tmp", timeout=None)
    assert comm.call_args.kwargs["timeout"] == 123


# --------------------------------------------------------- spawn arguments


async def test_container_command_args_and_spawn_options():
    with _spawn_patch(FakeProcess()) as spawn:
        await execute_command_in_container("box", "ls -l")
    spawn.assert_awaited_once()
    assert list(spawn.call_args.args) == ["docker", "exec", "box", "sh", "-c", "ls -l"]
    kw = spawn.call_args.kwargs
    assert kw["stdin"] == asyncio.subprocess.DEVNULL
    assert kw["start_new_session"] is True


async def test_container_workdir_flag_and_empty_string_passthrough():
    with _spawn_patch(FakeProcess()) as spawn:
        await execute_command_in_container("box", "x", workdir="/app")
    assert list(spawn.call_args.args) == [
        "docker", "exec", "-w", "/app", "box", "sh", "-c", "x"
    ]
    with _spawn_patch(FakeProcess()) as spawn:
        await execute_command_in_container("box", "x", workdir="")
    assert list(spawn.call_args.args)[:4] == ["docker", "exec", "-w", ""]
    assert "-t" not in spawn.call_args.args


async def test_cli_base_args_always_skip_permissions():
    with _spawn_patch(FakeProcess()) as spawn:
        await _run_cli()
    args = list(spawn.call_args.args)
    assert args == ["claude", "-p", "do it", "--dangerously-skip-permissions"]
    assert spawn.call_args.kwargs["cwd"] == "/tmp"
    assert spawn.call_args.kwargs["stdin"] == asyncio.subprocess.DEVNULL


async def test_model_is_long_form_and_effort_follows():
    with _spawn_patch(FakeProcess()) as spawn:
        await _run_cli(model="opus", effort="high", claude_cli_path="/bin/c")
    args = list(spawn.call_args.args)
    assert args[0] == "/bin/c"
    assert "--dangerously-skip-permissions" in args
    assert "-m" not in args
    i = args.index("--model")
    assert args[i : i + 4] == ["--model", "opus", "--effort", "high"]


async def test_effort_none_omits_flag():
    with _spawn_patch(FakeProcess()) as spawn:
        await _run_cli(model="opus")
    assert "--effort" not in spawn.call_args.args


async def test_persona_file_appends_content(tmp_path):
    persona = tmp_path / "p.md"
    persona.write_text("héllo persona", encoding="utf-8")
    with _spawn_patch(FakeProcess()) as spawn:
        await _run_cli(model="m", effort="low", persona_file=str(persona))
    args = list(spawn.call_args.args)
    assert args[-6:] == [
        "--model", "m", "--effort", "low", "--append-system-prompt", "héllo persona"
    ]


async def test_persona_none_omits_flag():
    with _spawn_patch(FakeProcess()) as spawn:
        await _run_cli(persona_file=None)
    assert "--append-system-prompt" not in spawn.call_args.args


async def test_missing_persona_raises_before_spawn(tmp_path):
    with _spawn_patch(FakeProcess()) as spawn:
        with pytest.raises(FileNotFoundError, match="coding-agent persona not found"):
            await _run_cli(persona_file=str(tmp_path / "nope.md"))
    spawn.assert_not_called()


async def test_directory_persona_raises_before_spawn(tmp_path):
    with _spawn_patch(FakeProcess()) as spawn:
        with pytest.raises(FileNotFoundError):
            await _run_cli(persona_file=str(tmp_path))
    spawn.assert_not_called()


# ------------------------------------------------------ environment scrubbing


async def _child_env(**kwargs):
    with _spawn_patch(FakeProcess()) as spawn:
        await _run_cli(**kwargs)
    return spawn.call_args.kwargs["env"]


async def test_anthropic_key_and_host_root_stripped(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk")
    monkeypatch.setenv("HOST_PROJECT_ROOT", "/host")
    env = await _child_env()
    assert "ANTHROPIC_API_KEY" not in env
    assert "HOST_PROJECT_ROOT" not in env
    assert os.environ["ANTHROPIC_API_KEY"] == "sk"
    assert os.environ["HOST_PROJECT_ROOT"] == "/host"


async def test_dead_otel_vars_absent_and_scrubbed(monkeypatch):
    for var in tools._DEAD_OTEL_VARS:
        monkeypatch.delenv(var, raising=False)
    env = await _child_env()
    assert not set(tools._DEAD_OTEL_VARS) & set(env)
    for var in tools._DEAD_OTEL_VARS:
        monkeypatch.setenv(var, "1")
    env = await _child_env()
    assert not set(tools._DEAD_OTEL_VARS) & set(env)
    assert all(os.environ[v] == "1" for v in tools._DEAD_OTEL_VARS)


async def test_calling_session_vars_scrubbed_but_other_claude_vars_pass(monkeypatch):
    stripped = [
        "DELTA_SHELL_GUARD", "CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT",
        "CLAUDE_CODE_A", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT",
    ]
    for name in stripped:
        monkeypatch.setenv(name, "x")
    monkeypatch.setenv("CLAUDE_API_KEY", "k")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/cfg")
    env = await _child_env()
    assert not set(stripped) & set(env)
    assert env["CLAUDE_API_KEY"] == "k"
    assert env["CLAUDE_CONFIG_DIR"] == "/cfg"
    assert all(os.environ[n] == "x" for n in stripped)


async def test_tracing_vars_scrubbed_and_google_key_kept(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "g")
    for var in tools._TRACING_VARS:
        monkeypatch.setenv(var, "t")
    env = await _child_env()
    assert not set(tools._TRACING_VARS) & set(env)
    assert env["GOOGLE_API_KEY"] == "g"
    assert all(os.environ[v] == "t" for v in tools._TRACING_VARS)


@pytest.mark.parametrize("initial", [None, "0"])
async def test_foreman_session_var_forced_to_one(monkeypatch, initial):
    if initial is None:
        monkeypatch.delenv("DELTA_FOREMAN_SESSION", raising=False)
    else:
        monkeypatch.setenv("DELTA_FOREMAN_SESSION", initial)
    env = await _child_env()
    assert env["DELTA_FOREMAN_SESSION"] == "1"
    assert os.environ.get("DELTA_FOREMAN_SESSION") == initial


# ------------------------------------------- _communicate_or_kill_group (mocked)


def _timing_out_process():
    process = MagicMock()
    process.pid = 31337
    process.communicate = AsyncMock(side_effect=asyncio.TimeoutError)
    process.wait = AsyncMock(return_value=-9)
    return process


async def test_timeout_kills_group_and_reaps_once():
    process = _timing_out_process()
    with patch.object(tools.os, "killpg", side_effect=ProcessLookupError) as killpg:
        with pytest.raises(asyncio.TimeoutError):
            await _communicate_or_kill_group(process, timeout=1)
    killpg.assert_called_once_with(31337, signal.SIGKILL)
    assert process.wait.await_count == 1


async def test_cancellation_kills_group_and_reraises_cancelled():
    process = _timing_out_process()
    process.communicate = AsyncMock(side_effect=asyncio.CancelledError)
    with patch.object(tools.os, "killpg") as killpg:
        with pytest.raises(asyncio.CancelledError):
            await _communicate_or_kill_group(process, timeout=1)
    killpg.assert_called_once_with(31337, signal.SIGKILL)
    assert process.wait.await_count == 1


async def test_hanging_reap_is_bounded():
    process = _timing_out_process()

    async def never():
        await asyncio.sleep(3600)

    process.wait = never
    start = time.monotonic()
    with patch.object(tools.os, "killpg"), patch.object(
        tools, "_REAP_TIMEOUT_SECONDS", 0.05
    ):
        with pytest.raises(asyncio.TimeoutError):
            await _communicate_or_kill_group(process, timeout=1)
    assert time.monotonic() - start < 1


async def test_communicate_success_returns_streams():
    process = FakeProcess(b"a", b"b")
    assert await _communicate_or_kill_group(process, timeout=1) == (b"a", b"b")


# ------------------------------------------- real process group discipline


def _is_dead(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    out = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        capture_output=True, text=True, timeout=10,
    ).stdout.strip()
    return out == "" or out.startswith("Z")


async def _wait_for_pid(pidfile) -> int:
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            return int(pidfile.read_text().strip())
        await asyncio.sleep(0.05)
    raise AssertionError("grandchild pid never written")


async def _assert_dead(pid: int):
    for _ in range(40):
        if _is_dead(pid):
            return
        await asyncio.sleep(0.05)
    os.kill(pid, signal.SIGKILL)
    raise AssertionError(f"grandchild {pid} survived")


def _fake_script(path, pidfile):
    path.write_text(
        "#!/bin/sh\n"
        f"sleep 60 &\necho $! > {pidfile}\nwait\n"
    )
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


class TestProcessGroupDiscipline:
    async def test_a_cli_hang_held_by_a_grandchild_is_bounded(self, tmp_path):
        pidfile = tmp_path / "pid"
        script = _fake_script(tmp_path / "claude", pidfile)
        start = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await invoke_claude_cli(
                "p", str(tmp_path), claude_cli_path=script, timeout=0.3
            )
        assert time.monotonic() - start < 0.3 + tools._REAP_TIMEOUT_SECONDS + 1
        await _assert_dead(await _wait_for_pid(pidfile))

    async def test_a_container_command_hang_held_by_a_grandchild_is_bounded(
        self, tmp_path, monkeypatch
    ):
        pidfile = tmp_path / "pid"
        bindir = tmp_path / "bin"
        bindir.mkdir()
        _fake_script(bindir / "docker", pidfile)
        monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
        start = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await execute_command_in_container("box", "x", timeout=0.3)
        assert time.monotonic() - start < 0.3 + tools._REAP_TIMEOUT_SECONDS + 1
        await _assert_dead(await _wait_for_pid(pidfile))

    async def test_cancelling_the_cli_kills_its_process_group(self, tmp_path):
        pidfile = tmp_path / "pid"
        script = _fake_script(tmp_path / "claude", pidfile)
        task = asyncio.create_task(
            invoke_claude_cli("p", str(tmp_path), claude_cli_path=script, timeout=30)
        )
        pid = await _wait_for_pid(pidfile)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _assert_dead(pid)

    async def test_both_wrappers_start_the_child_in_its_own_session(self):
        with _spawn_patch(FakeProcess()) as spawn:
            await _run_cli()
            assert spawn.call_args.kwargs["start_new_session"] is True
        with _spawn_patch(FakeProcess()) as spawn:
            await execute_command_in_container("box", "x")
            assert spawn.call_args.kwargs["start_new_session"] is True
