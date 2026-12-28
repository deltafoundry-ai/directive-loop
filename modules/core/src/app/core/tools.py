"""Bounded subprocess wrappers: `docker exec` and the Claude CLI."""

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
    """Return the process output; on timeout or cancellation, kill its group and re-raise.

    The process must lead its own group. The whole group is killed because a grandchild that
    holds the inherited pipes keeps `process.wait()` from returning after the child is dead.
    """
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


async def execute_command_in_container(
    container_name: str,
    command: str,
    workdir: str | None = None,
    timeout: int = 300,
) -> Tuple[int, str, str]:
    """Run `command` with `sh -c` in a container and return (exit code, stdout, stderr)."""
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


def _is_calling_session_var(name: str) -> bool:
    """Tell whether `name` belongs to the session that is launching the CLI."""
    if name == _SHELL_GUARD_VAR or name in _CLAUDE_SESSION_VARS:
        return True
    return name.startswith(_CLAUDE_SESSION_PREFIX) and name not in _CLAUDE_LOGIN_VARS


def _coder_tmpdir(project_path: str) -> Path:
    """Return the temporary directory of the coding sessions that work on `project_path`."""
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(Path(project_path).resolve()))
    return Path(_CODER_TMPDIR_ROOT) / f"{_CODER_TMPDIR_PREFIX}{slug}"


def _coder_env(project_path: str) -> dict[str, str]:
    """Return the CLI's environment, making its temporary directory if the project exists."""
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("HOST_PROJECT_ROOT", None)
    for name in [key for key in env if key.startswith(_COMPOSE_PREFIX)]:
        del env[name]
    for name in _DEAD_OTEL_VARS:
        env.pop(name, None)
    for name in [key for key in env if _is_calling_session_var(key)]:
        del env[name]
    for name in _TRACING_VARS:
        env.pop(name, None)
    env[_FOREMAN_SESSION_VAR] = "1"

    temp_dir = _coder_tmpdir(project_path)
    if Path(project_path).resolve().is_dir():
        temp_dir.mkdir(exist_ok=True)
    env["TMPDIR"] = str(temp_dir)
    return env


async def invoke_claude_cli(
    prompt: str,
    project_path: str,
    claude_cli_path: str = "claude",
    model: str | None = None,
    timeout: int | None = None,
    effort: str | None = None,
    persona_file: str | None = None,
) -> Tuple[int, str, str]:
    """Run one Claude CLI session in `project_path` and return (exit code, stdout, stderr).

    `timeout` defaults to `defaults.foreman_timeout`. A `persona_file` that is not a file
    raises `FileNotFoundError` before anything is spawned.
    """
    if timeout is None:
        timeout = get_foreman_timeout()

    cmd = [claude_cli_path, "-p", prompt, "--dangerously-skip-permissions"]
    if model is not None:
        cmd += ["--model", model]
    if effort is not None:
        cmd += ["--effort", effort]
    if persona_file is not None:
        persona = Path(persona_file)
        if not persona.is_file():
            raise FileNotFoundError(f"coding-agent persona not found: {persona_file}")
        cmd += ["--append-system-prompt", persona.read_text(encoding="utf-8")]

    clean_env = _coder_env(project_path)
    process = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=project_path,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=clean_env,
        start_new_session=True,
    )
    stdout, stderr = await _communicate_or_kill_group(process, timeout=timeout)
    return process.returncode, stdout.decode(), stderr.decode()
