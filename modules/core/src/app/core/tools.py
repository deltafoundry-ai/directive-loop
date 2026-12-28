"""Async execution wrappers: container commands and Claude Code CLI subprocesses."""
import asyncio
import os
import re
import signal
from pathlib import Path
from typing import Tuple

from app.core.config_loader import get_foreman_timeout

_REAP_TIMEOUT_SECONDS: int = 2
_COMPOSE_PREFIX: str = "COMPOSE_"
_DEAD_OTEL_VARS: tuple[str, ...] = (
    "CLAUDE_CODE_ENABLE_TELEMETRY",
    "OTEL_LOGS_EXPORTER",
    "OTEL_EXPORTER_OTLP_PROTOCOL",
    "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_LOGS_EXPORT_INTERVAL",
    "OTEL_LOG_USER_PROMPTS",
)
_SHELL_GUARD_VAR: str = "DELTA_SHELL_GUARD"
_CLAUDE_SESSION_VARS: tuple[str, ...] = ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT")
_CLAUDE_SESSION_PREFIX: str = "CLAUDE_CODE_"
_CLAUDE_LOGIN_VARS: tuple[str, ...] = ("CLAUDE_CODE_OAUTH_TOKEN",)
_TRACING_VARS: tuple[str, ...] = (
    "TRACE_TO_LANGSMITH",
    "CC_LANGSMITH_API_KEY",
    "CC_LANGSMITH_PROJECT",
)
_FOREMAN_SESSION_VAR: str = "DELTA_FOREMAN_SESSION"
_CODER_TMPDIR_ROOT: str = "/tmp"
_CODER_TMPDIR_PREFIX: str = "dl"


async def _communicate_or_kill_group(
    process: asyncio.subprocess.Process, timeout: int | float | None
) -> Tuple[bytes, bytes]:
    """Wait for the process output; on timeout or cancellation kill its whole group."""
    try:
        return await asyncio.wait_for(process.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), timeout=_REAP_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            pass
        raise


def _is_calling_session_var(name: str) -> bool:
    if name == _SHELL_GUARD_VAR or name in _CLAUDE_SESSION_VARS:
        return True
    return name.startswith(_CLAUDE_SESSION_PREFIX) and name not in _CLAUDE_LOGIN_VARS


def _coder_tmpdir(project_path: str | Path) -> Path:
    resolved = Path(project_path).resolve()
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(resolved))
    return Path(_CODER_TMPDIR_ROOT) / f"{_CODER_TMPDIR_PREFIX}{slug}"


async def execute_command_in_container(
    container_name: str,
    command: str,
    workdir: str | None = None,
    timeout: int = 300,
) -> Tuple[int, str, str]:
    cmd = ["docker", "exec"]
    if workdir is not None:
        cmd += ["-w", workdir]
    cmd += [container_name, "sh", "-c", command]
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    stdout, stderr = await _communicate_or_kill_group(process, timeout=timeout)
    return process.returncode, stdout.decode(), stderr.decode()


async def invoke_claude_cli(
    prompt: str,
    project_path: str,
    claude_cli_path: str = "claude",
    model: str | None = None,
    timeout: int | None = None,
    effort: str | None = None,
    persona_file: str | None = None,
) -> Tuple[int, str, str]:
    if persona_file is not None and not Path(persona_file).is_file():
        raise FileNotFoundError(f"coding-agent persona not found: {persona_file}")
    if timeout is None:
        timeout = get_foreman_timeout()

    cmd = [claude_cli_path, "-p", prompt, "--dangerously-skip-permissions"]
    if model is not None:
        cmd += ["--model", model]
    if effort is not None:
        cmd += ["--effort", effort]
    if persona_file is not None:
        cmd += ["--append-system-prompt", Path(persona_file).read_text(encoding="utf-8")]

    env = os.environ.copy()
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("HOST_PROJECT_ROOT", None)
    for key in [k for k in env if k.startswith(_COMPOSE_PREFIX)]:
        env.pop(key, None)
    for dead_var in _DEAD_OTEL_VARS:
        env.pop(dead_var, None)
    for key in [k for k in env if _is_calling_session_var(k)]:
        env.pop(key, None)
    for tracing_var in _TRACING_VARS:
        env.pop(tracing_var, None)
    env[_FOREMAN_SESSION_VAR] = "1"

    temp_dir = _coder_tmpdir(project_path)
    if Path(project_path).resolve().is_dir():
        temp_dir.mkdir(exist_ok=True)
    env["TMPDIR"] = str(temp_dir)

    process = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=project_path,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    stdout, stderr = await _communicate_or_kill_group(process, timeout=timeout)
    return process.returncode, stdout.decode(), stderr.decode()
