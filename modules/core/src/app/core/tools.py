"""Async subprocess wrappers for container commands and Claude CLI sessions."""
import asyncio
import os
import re
import signal
from pathlib import Path
from typing import Tuple

from app.core.config_loader import get_foreman_timeout

_REAP_TIMEOUT_SECONDS: int = 2
_COMPOSE_PREFIX: str = "COMPOSE_"
_SHELL_GUARD_VAR: str = "DELTA_SHELL_GUARD"
_CLAUDE_SESSION_VARS: tuple[str, ...] = ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT")
_CLAUDE_SESSION_PREFIX: str = "CLAUDE_CODE_"
_CLAUDE_LOGIN_VARS: tuple[str, ...] = ("CLAUDE_CODE_OAUTH_TOKEN",)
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
_CODER_TMPDIR_ROOT: str = "/tmp"
_CODER_TMPDIR_PREFIX: str = "dl"


def _is_calling_session_var(name: str) -> bool:
    if name == _SHELL_GUARD_VAR or name in _CLAUDE_SESSION_VARS:
        return True
    return name.startswith(_CLAUDE_SESSION_PREFIX) and name not in _CLAUDE_LOGIN_VARS


def _coder_tmpdir(project_path: str) -> Path:
    resolved = str(Path(project_path).resolve())
    slug = re.sub(r"[^A-Za-z0-9]", "-", resolved)
    return Path(_CODER_TMPDIR_ROOT) / f"{_CODER_TMPDIR_PREFIX}{slug}"


async def _communicate_or_kill_group(
    process: asyncio.subprocess.Process, timeout: int | float | None
) -> Tuple[bytes, bytes]:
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
    args = ["docker", "exec"]
    if workdir is not None:
        args += ["-w", workdir]
    args += [container_name, "sh", "-c", command]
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
    if timeout is None:
        timeout = get_foreman_timeout()

    persona_content: str | None = None
    if persona_file is not None:
        if not Path(persona_file).is_file():
            raise FileNotFoundError(f"coding-agent persona not found: {persona_file}")
        persona_content = Path(persona_file).read_text(encoding="utf-8")

    args = [claude_cli_path, "-p", prompt, "--dangerously-skip-permissions"]
    if model is not None:
        args += ["--model", model]
    if effort is not None:
        args += ["--effort", effort]
    if persona_content is not None:
        args += ["--append-system-prompt", persona_content]

    clean_env = os.environ.copy()
    clean_env.pop("ANTHROPIC_API_KEY", None)
    clean_env.pop("HOST_PROJECT_ROOT", None)
    for key in [k for k in clean_env if k.startswith(_COMPOSE_PREFIX)]:
        clean_env.pop(key, None)
    for var in _DEAD_OTEL_VARS:
        clean_env.pop(var, None)
    for key in [k for k in clean_env if _is_calling_session_var(k)]:
        clean_env.pop(key, None)
    for var in _TRACING_VARS:
        clean_env.pop(var, None)
    clean_env[_FOREMAN_SESSION_VAR] = "1"

    temp_dir = _coder_tmpdir(project_path)
    if Path(project_path).resolve().is_dir():
        temp_dir.mkdir(exist_ok=True)
    clean_env["TMPDIR"] = str(temp_dir)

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
    return process.returncode, stdout.decode(), stderr.decode()
