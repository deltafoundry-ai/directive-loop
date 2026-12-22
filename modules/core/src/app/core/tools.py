"""Async subprocess wrappers for container commands and the Claude CLI.

Both wrappers run without a shell on the host side, in their own process group,
which is killed whole on timeout or cancellation.
"""
import asyncio
import os
import re
import signal
from pathlib import Path
from typing import Tuple

from app.core.config_loader import get_foreman_timeout

# Upper bound on reaping a killed child.
_REAP_TIMEOUT_SECONDS: int = 2

# What the calling session exports, which a child session must not inherit.
_SHELL_GUARD_VAR: str = "DELTA_SHELL_GUARD"
_CLAUDE_SESSION_VARS: tuple[str, ...] = ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT")
_CLAUDE_SESSION_PREFIX: str = "CLAUDE_CODE_"

# Compose settings would redirect a child's ``docker compose`` to another project.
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

_TRACING_VARS: tuple[str, ...] = (
    "TRACE_TO_LANGSMITH",
    "CC_LANGSMITH_API_KEY",
    "CC_LANGSMITH_PROJECT",
)

# Marks a child as a Foreman-started session.
_FOREMAN_SESSION_VAR: str = "DELTA_FOREMAN_SESSION"

# The child's TMPDIR is ``<root>/<prefix><project path slug>``.
_CODER_TMPDIR_ROOT: str = "/tmp"
_CODER_TMPDIR_PREFIX: str = "dl"


def _is_calling_session_var(name: str) -> bool:
    """Return whether ``name`` belongs to the calling session."""
    return (
        name == _SHELL_GUARD_VAR
        or name in _CLAUDE_SESSION_VARS
        or name.startswith(_CLAUDE_SESSION_PREFIX)
    )


def _coder_tmpdir(project_path: str) -> Path:
    """Return the child's temporary directory for ``project_path``.

    It lies outside the project, so a directory made under it is not inside
    the project's git repository.
    """
    resolved = str(Path(project_path).resolve())
    slug = re.sub(r"[^A-Za-z0-9]", "-", resolved)
    return Path(_CODER_TMPDIR_ROOT) / f"{_CODER_TMPDIR_PREFIX}{slug}"


async def _communicate_or_kill_group(
    process: asyncio.subprocess.Process, timeout: int | float | None
) -> Tuple[bytes, bytes]:
    """Return the child's output, killing its process group if the wait ends early.

    The group is killed because a background grandchild holds the pipes open
    after the child itself is dead.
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
    """Run ``command`` with ``sh -c`` in a container.

    Returns ``(exit_code, stdout, stderr)``. Raises ``asyncio.TimeoutError`` on
    timeout and ``UnicodeDecodeError`` on output that is not UTF-8.
    """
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
    return (process.returncode, stdout.decode(), stderr.decode())


async def invoke_claude_cli(
    prompt: str,
    project_path: str,
    claude_cli_path: str = "claude",
    model: str | None = None,
    timeout: int | None = None,
    effort: str | None = None,
    persona_file: str | None = None,
) -> Tuple[int, str, str]:
    """Run one non-interactive Claude CLI session in ``project_path``.

    ``timeout=None`` takes ``defaults.foreman_timeout`` from ``workflow.yaml``.
    Returns ``(exit_code, stdout, stderr)``. Raises ``FileNotFoundError`` before
    spawning if ``persona_file`` is not a file, ``ValueError`` on a missing or
    invalid timeout setting, ``asyncio.TimeoutError`` on timeout and
    ``UnicodeDecodeError`` on output that is not UTF-8.
    """
    if persona_file is not None:
        persona_path = Path(persona_file)
        if not persona_path.is_file():
            raise FileNotFoundError(f"coding-agent persona not found: {persona_file}")
        persona_content = persona_path.read_text(encoding="utf-8")

    if timeout is None:
        timeout = get_foreman_timeout()

    cmd = [claude_cli_path, "-p", prompt, "--dangerously-skip-permissions"]
    if model is not None:
        cmd.extend(["--model", model])
    if effort is not None:
        cmd.extend(["--effort", effort])
    if persona_file is not None:
        cmd.extend(["--append-system-prompt", persona_content])

    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("HOST_PROJECT_ROOT", None)
    for key in list(env):
        if key.startswith(_COMPOSE_PREFIX):
            env.pop(key, None)
    for dead_var in _DEAD_OTEL_VARS:
        env.pop(dead_var, None)
    for key in list(env):
        if _is_calling_session_var(key):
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
        start_new_session=True,
        env=env,
    )
    stdout, stderr = await _communicate_or_kill_group(process, timeout=timeout)
    return (process.returncode, stdout.decode(), stderr.decode())
