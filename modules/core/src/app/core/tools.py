"""Async subprocess wrappers for container commands and the Claude CLI."""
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
    """True for env names that identify the calling Claude/Delta session."""
    return (
        name == _SHELL_GUARD_VAR
        or name in _CLAUDE_SESSION_VARS
        or name.startswith(_CLAUDE_SESSION_PREFIX)
    )


async def _communicate_or_kill_group(
    process: asyncio.subprocess.Process, timeout: int | float | None
) -> Tuple[bytes, bytes]:
    """Read the process output; on timeout or cancellation kill its whole group."""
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
    """Run ``command`` in a container via ``docker exec``; return (code, stdout, stderr)."""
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
    stdout_bytes, stderr_bytes = await _communicate_or_kill_group(
        process, timeout=timeout
    )
    returncode = process.returncode if process.returncode is not None else 0
    return (returncode, stdout_bytes.decode(), stderr_bytes.decode())


async def invoke_claude_cli(
    prompt: str,
    project_path: str,
    claude_cli_path: str = "claude",
    model: str | None = None,
    timeout: int | None = None,
    effort: str | None = None,
    persona_file: str | None = None,
) -> Tuple[int, str, str]:
    """Run the Claude CLI headlessly in ``project_path``; return (code, stdout, stderr)."""
    if persona_file is not None:
        path = Path(persona_file)
        if not path.is_file():
            raise FileNotFoundError(f"coding-agent persona not found: {persona_file}")

    if timeout is None:
        timeout = get_foreman_timeout()

    args = [claude_cli_path, "-p", prompt, "--dangerously-skip-permissions"]
    if model is not None:
        args.extend(["--model", model])
    if effort is not None:
        args.extend(["--effort", effort])
    if persona_file is not None:
        args.extend(
            ["--append-system-prompt", Path(persona_file).read_text(encoding="utf-8")]
        )

    env = os.environ.copy()
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("HOST_PROJECT_ROOT", None)
    for dead_var in _DEAD_OTEL_VARS:
        env.pop(dead_var, None)
    for k in list(env.keys()):
        if _is_calling_session_var(k):
            env.pop(k, None)
    for tracing_var in _TRACING_VARS:
        env.pop(tracing_var, None)
    env[_FOREMAN_SESSION_VAR] = "1"

    process = await asyncio.create_subprocess_exec(
        *args,
        cwd=project_path,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    stdout_bytes, stderr_bytes = await _communicate_or_kill_group(
        process, timeout=timeout
    )
    returncode = process.returncode if process.returncode is not None else 0
    return (returncode, stdout_bytes.decode(), stderr_bytes.decode())
