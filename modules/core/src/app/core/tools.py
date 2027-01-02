"""Async subprocess wrappers for ``docker exec`` and the Claude CLI."""

import asyncio
import os
import re
import signal
from pathlib import Path
from typing import Tuple

from app.core.config_loader import get_foreman_timeout

# Seconds allowed to reap a child after its process group is killed.
_REAP_TIMEOUT_SECONDS: int = 2

# Credentials the Claude CLI child must not see, matched by exact name.
_SECRET_VARS: tuple[str, ...] = ("GOOGLE_API_KEY",)

# Compose settings of the calling shell would redirect the child's compose commands.
_COMPOSE_PREFIX: str = "COMPOSE_"

# Telemetry settings no longer in use; removed even when the parent exports them.
_DEAD_OTEL_VARS: tuple[str, ...] = (
    "CLAUDE_CODE_ENABLE_TELEMETRY",
    "OTEL_LOGS_EXPORTER",
    "OTEL_EXPORTER_OTLP_PROTOCOL",
    "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_LOGS_EXPORT_INTERVAL",
    "OTEL_LOG_USER_PROMPTS",
)

# What a calling Claude Code session exports about itself. The login token stays.
_SHELL_GUARD_VAR: str = "DELTA_SHELL_GUARD"
_CLAUDE_SESSION_VARS: tuple[str, ...] = ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT")
_CLAUDE_SESSION_PREFIX: str = "CLAUDE_CODE_"
_CLAUDE_LOGIN_VARS: tuple[str, ...] = ("CLAUDE_CODE_OAUTH_TOKEN",)

_TRACING_VARS: tuple[str, ...] = (
    "TRACE_TO_LANGSMITH",
    "CC_LANGSMITH_API_KEY",
    "CC_LANGSMITH_PROJECT",
)

# Marks a session as started by the Foreman; the build fence reads it.
_FOREMAN_SESSION_VAR: str = "DELTA_FOREMAN_SESSION"

# The child's temporary directory lives outside the project, so that a scratch
# directory inside it never finds the build's git repository.
_CODER_TMPDIR_ROOT: str = "/tmp"
_CODER_TMPDIR_PREFIX: str = "dl"


def _is_calling_session_var(name: str) -> bool:
    """Return whether ``name`` describes the Claude Code session calling us."""
    if name == _SHELL_GUARD_VAR or name in _CLAUDE_SESSION_VARS:
        return True
    return name.startswith(_CLAUDE_SESSION_PREFIX) and name not in _CLAUDE_LOGIN_VARS


def _coder_tmpdir(project_path: str) -> Path:
    """Return the temporary directory for a Claude CLI run in ``project_path``."""
    slug = re.sub(r"[^A-Za-z0-9]", "-", str(Path(project_path).resolve()))
    return Path(_CODER_TMPDIR_ROOT) / f"{_CODER_TMPDIR_PREFIX}{slug}"


async def _communicate_or_kill_group(process, timeout) -> Tuple[bytes, bytes]:
    """Return the output of ``process``, killing its group on timeout or cancel.

    ``process`` must lead its own process group. A grandchild that holds the
    pipes open would otherwise keep ``process.wait()`` blocked after the direct
    child is gone. A child in its own session also misses the operator's
    Ctrl-C, hence the cancellation case.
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
        # Re-raises the original error, not the reap's own timeout.
        raise


async def execute_command_in_container(
    container_name: str,
    command: str,
    workdir: str | None = None,
    timeout: int = 300,
) -> Tuple[int, str, str]:
    """Run ``command`` with ``sh -c`` inside a running container.

    Returns ``(exit_code, stdout, stderr)``. Raises ``asyncio.TimeoutError``
    after ``timeout`` seconds, and ``UnicodeDecodeError`` on non-UTF-8 output.
    """
    args = ["docker", "exec"]
    if workdir is not None:
        args.extend(["-w", workdir])
    args.extend([container_name, "sh", "-c", command])

    process = await asyncio.create_subprocess_exec(
        *args,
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
    """Run one non-interactive Claude CLI session in ``project_path``.

    Returns ``(exit_code, stdout, stderr)``. A ``timeout`` of ``None`` uses
    ``defaults.foreman_timeout``. Raises ``FileNotFoundError`` before the spawn
    when ``persona_file`` is given and is not a file, ``asyncio.TimeoutError``
    on timeout, and ``UnicodeDecodeError`` on non-UTF-8 output.
    """
    if timeout is None:
        timeout = get_foreman_timeout()

    # Without the permission flag a headless session cannot answer its own
    # prompts, and exits 0 having done nothing.
    args = [claude_cli_path, "-p", prompt, "--dangerously-skip-permissions"]
    if model is not None:
        # Long form only: the CLI silently ignores "-m".
        args.extend(["--model", model])
    if effort is not None:
        args.extend(["--effort", effort])
    if persona_file is not None:
        persona = Path(persona_file)
        if not persona.is_file():
            raise FileNotFoundError(f"coding-agent persona not found: {persona_file}")
        args.extend(["--append-system-prompt", persona.read_text(encoding="utf-8")])

    env = os.environ.copy()
    # The CLI has its own login; a key here would bill API credits instead.
    env.pop("ANTHROPIC_API_KEY", None)
    for name in _SECRET_VARS:
        env.pop(name, None)
    # Compose ranks the shell above a target's .env, so an inherited value
    # would mount another tree.
    env.pop("HOST_PROJECT_ROOT", None)
    for name in [key for key in env if key.startswith(_COMPOSE_PREFIX)]:
        env.pop(name)
    for dead_var in _DEAD_OTEL_VARS:
        env.pop(dead_var, None)
    for name in [key for key in env if _is_calling_session_var(key)]:
        env.pop(name)
    for tracing_var in _TRACING_VARS:
        env.pop(tracing_var, None)
    env[_FOREMAN_SESSION_VAR] = "1"
    temp_dir = _coder_tmpdir(project_path)
    if Path(project_path).resolve().is_dir():
        # Never emptied: a later phase may read what an earlier one wrote.
        temp_dir.mkdir(exist_ok=True)
    env["TMPDIR"] = str(temp_dir)

    process = await asyncio.create_subprocess_exec(
        *args,
        cwd=project_path,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    stdout, stderr = await _communicate_or_kill_group(process, timeout=timeout)
    return process.returncode, stdout.decode(), stderr.decode()
