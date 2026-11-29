"""Async subprocess wrappers: container command execution and Claude CLI invocation."""

import asyncio
import os
import signal
from pathlib import Path
from typing import Tuple

from app.core.config_loader import get_foreman_timeout

_REAP_TIMEOUT_SECONDS: int = 2

_SHELL_GUARD_VAR: str = "DELTA_SHELL_GUARD"
_CLAUDE_SESSION_VARS: tuple[str, ...] = ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT")
_CLAUDE_SESSION_PREFIX: str = "CLAUDE_CODE_"

_DEAD_OTEL_VARS: tuple[str, ...] = (
    "CLAUDE_CODE_ENABLE_TELEMETRY",
    "OTEL_LOGS_EXPORTER",
    "OTEL_EXPORTER_OTLP_PROTOCOL",
    "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_LOGS_EXPORT_INTERVAL",
    "OTEL_LOG_USER_PROMPTS",
)

_TRACING_VARS: tuple[str, ...] = (
    "TRACE_TO_LANGSMITH",
    "CC_LANGSMITH_API_KEY",
    "CC_LANGSMITH_PROJECT",
)

_FOREMAN_SESSION_VAR: str = "DELTA_FOREMAN_SESSION"


def _is_calling_session_var(name: str) -> bool:
    """Return True if ``name`` belongs to the calling Claude session and must not be inherited."""
    return (
        name == _SHELL_GUARD_VAR
        or name in _CLAUDE_SESSION_VARS
        or name.startswith(_CLAUDE_SESSION_PREFIX)
    )


async def _communicate_or_kill_group(
    process: asyncio.subprocess.Process, timeout: int | float | None
) -> Tuple[bytes, bytes]:
    """Read the process's output; on timeout or cancellation kill its group and reap it, bounded."""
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
    """Run ``command`` via ``sh -c`` inside ``container_name``; return (exit_code, stdout, stderr)."""
    cmd = ["docker", "exec"]
    if workdir is not None:
        cmd.extend(["-w", workdir])
    cmd.extend([container_name, "sh", "-c", command])

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    stdout, stderr = await _communicate_or_kill_group(process, timeout=timeout)
    stdout_str = stdout.decode()
    stderr_str = stderr.decode()
    return process.returncode, stdout_str, stderr_str


async def invoke_claude_cli(
    prompt: str,
    project_path: str,
    claude_cli_path: str = "claude",
    model: str | None = None,
    timeout: int | None = None,
    effort: str | None = None,
    persona_file: str | None = None,
) -> Tuple[int, str, str]:
    """Run the Claude CLI headless in ``project_path``; return (exit_code, stdout, stderr)."""
    persona_text: str | None = None
    if persona_file is not None:
        if not Path(persona_file).is_file():
            raise FileNotFoundError(f"coding-agent persona not found: {persona_file}")
        persona_text = Path(persona_file).read_text(encoding="utf-8")

    if timeout is None:
        timeout = get_foreman_timeout()

    args = [claude_cli_path, "-p", prompt, "--dangerously-skip-permissions"]
    if model is not None:
        args.extend(["--model", model])
    if effort is not None:
        args.extend(["--effort", effort])
    if persona_text is not None:
        args.extend(["--append-system-prompt", persona_text])

    clean_env = os.environ.copy()
    clean_env.pop("ANTHROPIC_API_KEY", None)
    clean_env.pop("HOST_PROJECT_ROOT", None)
    for dead_var in _DEAD_OTEL_VARS:
        clean_env.pop(dead_var, None)
    for k in [name for name in clean_env if _is_calling_session_var(name)]:
        clean_env.pop(k, None)
    for tracing_var in _TRACING_VARS:
        clean_env.pop(tracing_var, None)
    clean_env[_FOREMAN_SESSION_VAR] = "1"

    process = await asyncio.create_subprocess_exec(
        *args,
        cwd=project_path,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=clean_env,
        start_new_session=True,
    )
    stdout, stderr = await _communicate_or_kill_group(process, timeout=timeout)
    stdout_str = stdout.decode()
    stderr_str = stderr.decode()
    return process.returncode, stdout_str, stderr_str
