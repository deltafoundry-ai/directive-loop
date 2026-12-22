"""Run a project's pending milestones in order, keeping a resumable cursor.

Run state lives in ``{project_path}/.ai/foreman_state.json``. This module is a
library; ``modules/orchestrator/scripts/foreman.py`` is its command line.
"""
import asyncio
import json
import logging
import os
import re
import signal
import time
import uuid
from enum import Enum
from pathlib import Path
from typing import List, Tuple

import app.core.config_loader as config_loader
import app.core.persistence as persistence
import app.core.tools as tools
import app.orchestrator.observability as observability

logger = logging.getLogger(__name__)

_MILESTONE_FILE_RE = re.compile(r"^MILESTONE_(\d+)\.md$")


class MilestoneStatus(str, Enum):
    """Outcome of one milestone, also persisted as the thread's status."""

    COMPLETE = "complete"
    PHASE1_FAILED = "phase1_failed"
    PHASE2_FAILED = "phase2_failed"
    TIMEOUT = "timeout"
    PAUSED_USAGE_LIMIT = "paused_usage_limit"


class _CliFailureClass(str, Enum):
    """Why a Claude CLI call failed, which decides how it is recovered."""

    TRANSIENT_API = "transient_api"
    USAGE_LIMIT = "usage_limit"
    FATAL = "fatal"


# Only the end of stdout is searched: earlier text is the agent's own prose.
_CLI_CLASSIFY_STDOUT_TAIL_CHARS = 500

# "reset" alone would match "connection reset by peer" and "git reset".
_CLI_USAGE_LIMIT_SIGNATURES = (
    "usage limit",
    "usage_limit",
    "session limit",
    "rate limit",
    "rate_limit",
    "429",
    "too many requests",
    "quota",
    "limit reached",
    "resets at",
    "reset at",
    "try again later",
)

# The space in "500 " keeps token counts such as "5000 tokens" from matching.
_CLI_TRANSIENT_API_SIGNATURES = (
    "overloaded",
    "internal server error",
    "500 ",
    "502",
    "503",
    "504",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "connection reset",
    "connection error",
    "econnreset",
    "temporarily unavailable",
    "api error",
)

_UNIT_SECONDS = {
    "s": 1,
    "sec": 1,
    "secs": 1,
    "seconds": 1,
    "m": 60,
    "min": 60,
    "mins": 60,
    "minutes": 60,
    "h": 3600,
    "hr": 3600,
    "hrs": 3600,
    "hours": 3600,
}
_UNIT_ALTERNATION = "|".join(sorted(_UNIT_SECONDS, key=len, reverse=True))

# A duration counts only after a trigger phrase, so that a pytest summary such
# as "passed in 2.38s" is not read as a reset window. Absolute clock times are
# deliberately not parsed: no match means a resumable pause.
_USAGE_RESET_PATTERNS = (
    # Retry-After is an HTTP header defined in seconds.
    re.compile(r"retry[- ]after[:\s]+(\d+)\s*(s|sec|secs|seconds)?\b", re.IGNORECASE),
    re.compile(
        rf"(?:try again|resets?|available|reset)\s+in\s+(\d+)\s*({_UNIT_ALTERNATION})\b",
        re.IGNORECASE,
    ),
)

_USAGE_WAIT_BUFFER_SECONDS = 15
_USAGE_WAIT_MAX_CYCLES = 2
_CODING_PERSONA_RELPATH = Path("blueprints") / "personas" / "CLAUDE_CODING_AGENT.md"

_GIT_SUBPROCESS_TIMEOUT_SECONDS = 10
_GIT_REAP_TIMEOUT_SECONDS = 2
_GIT_TIMEOUT_RETURNCODE = 124
_COMMIT_TITLE_MAX_CHARS = 60
_PHASE_LOG_TAIL_CHARS = 500
_COMMIT_TITLE_HEADING_RE = re.compile(
    r"^#{2,4}[ \t]+Milestone[ \t]+\d+[ \t]*[:\-\N{EM DASH}][ \t]*([^\n]+)$",
    re.MULTILINE,
)
_PHASE1_CONTEXT_TAIL_CHARS = 4000
_PHASE1_PERF_FLAG_THRESHOLD = 300.0
_OPERATOR_REVIEW_SENTINEL = "OPERATOR REVIEW REQUESTED:"
_OPERATOR_REVIEW_MAX_CHARS = 300


def _app_root_exists() -> bool:
    """Return whether the container's ``/app`` root is present."""
    return Path("/app").exists()


def _resolve_project_root() -> Path:
    """Return the framework root, by the same three tiers as the Plan CLI."""
    env_root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if env_root:
        return Path(env_root)
    if _app_root_exists():
        return Path("/app")
    return Path.cwd()


def discover_milestones(
    milestones_dir: Path, project_path: Path | None = None
) -> List[Tuple[int, Path]]:
    """Return ``(number, path)`` for each milestone file, ascending by number.

    With ``project_path``, milestones at or below its cursor are left out.
    """
    milestones = []
    for path in milestones_dir.iterdir():
        # fullmatch: ``$`` alone would also accept a trailing newline.
        match = _MILESTONE_FILE_RE.fullmatch(path.name)
        if match:
            milestones.append((int(match.group(1)), path))
    milestones.sort()

    cursor = None if project_path is None else _read_cursor(project_path)
    if cursor is None:
        return milestones
    return [(number, path) for number, path in milestones if number > cursor]


def _write_state(project_path: Path, state: dict) -> None:
    """Replace the state file atomically."""
    state_dir = project_path / ".ai"
    state_dir.mkdir(parents=True, exist_ok=True)
    temp_path = state_dir / "foreman_state.json.tmp"
    temp_path.write_text(json.dumps(state), encoding="utf-8")
    os.replace(temp_path, state_dir / "foreman_state.json")


def _read_state(project_path: Path) -> dict:
    """Return the state mapping, ``{}`` if there is no file or no mapping.

    Invalid JSON raises ``json.JSONDecodeError``.
    """
    try:
        text = (project_path / ".ai" / "foreman_state.json").read_text(
            encoding="utf-8"
        )
    except FileNotFoundError:
        return {}
    state = json.loads(text)
    return state if isinstance(state, dict) else {}


def _read_cursor(project_path: Path) -> int | None:
    """Return the last processed milestone number, if one is recorded."""
    value = _read_state(project_path).get("last_processed_milestone")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _read_operator_review(project_path: Path) -> dict | None:
    """Return the recorded operator-review entry, if it names a milestone."""
    entry = _read_state(project_path).get("operator_review")
    if (
        isinstance(entry, dict)
        and isinstance(entry.get("milestone"), int)
        and not isinstance(entry.get("milestone"), bool)
    ):
        return entry
    return None


def resolve_phase1_model(
    milestone_number: int,
    phase1_model: str | None,
    phase1_model_map: dict | None,
    model: str | None,
) -> str | None:
    """Return the Phase 1 model: map[n], map["default"], phase1_model, model."""
    if phase1_model_map is not None:
        for key in (milestone_number, "default"):
            if phase1_model_map.get(key) is not None:
                return phase1_model_map[key]
    return phase1_model if phase1_model is not None else model


def resolve_phase1_effort(phase1_effort: str | None, effort: str | None) -> str | None:
    """Return ``phase1_effort`` when set, else ``effort``."""
    return phase1_effort if phase1_effort is not None else effort


def classify_cli_failure(returncode: int, stdout: str, stderr: str) -> _CliFailureClass:
    """Classify a CLI result; an exit code of 0 is never retried or waited on."""
    if returncode == 0:
        return _CliFailureClass.FATAL

    haystack = f"{stderr}\n{stdout[-_CLI_CLASSIFY_STDOUT_TAIL_CHARS:]}".lower()
    if any(signature in haystack for signature in _CLI_USAGE_LIMIT_SIGNATURES):
        return _CliFailureClass.USAGE_LIMIT
    if any(signature in haystack for signature in _CLI_TRANSIENT_API_SIGNATURES):
        return _CliFailureClass.TRANSIENT_API
    return _CliFailureClass.FATAL


def _parse_usage_reset_seconds(stdout: str, stderr: str = "") -> int | None:
    """Return the seconds until a usage limit resets, if the output says."""
    haystack = f"{stderr}\n{stdout[-_CLI_CLASSIFY_STDOUT_TAIL_CHARS:]}"
    for pattern in _USAGE_RESET_PATTERNS:
        match = pattern.search(haystack)
        if match:
            amount, unit = match.groups()
            multiplier = _UNIT_SECONDS.get((unit or "s").lower())
            return None if multiplier is None else int(amount) * multiplier
    return None


async def _invoke_with_recovery(
    prompt: str,
    *,
    project_path: Path,
    milestone_number: int,
    phase: int,
    model: str | None,
    timeout: int | None,
    recovery: config_loader.RecoveryConfig,
    effort: str | None = None,
) -> Tuple[int, str, str, bool]:
    """Run one phase's CLI call, retrying or waiting out recoverable failures.

    Returns ``(rc, stdout, stderr, paused)``. ``paused`` is true only for a
    usage limit that cannot be waited out. ``FileNotFoundError`` (no persona)
    and ``asyncio.TimeoutError`` propagate.
    """
    attempt = 0
    usage_wait_cycles = 0
    while True:
        rc, stdout, stderr = await tools.invoke_claude_cli(
            prompt=prompt,
            project_path=str(project_path),
            model=model,
            timeout=timeout,
            effort=effort,
            persona_file=str(Path(project_path) / _CODING_PERSONA_RELPATH),
        )
        if rc == 0:
            return (0, stdout, stderr, False)

        failure = classify_cli_failure(rc, stdout, stderr)
        if failure == _CliFailureClass.TRANSIENT_API:
            if attempt >= recovery.api_retry_max:
                return (rc, stdout, stderr, False)
            delay = recovery.api_retry_base_delay_seconds * (3**attempt)
            logger.warning(
                f"MILESTONE {milestone_number} Phase {phase} transient API error "
                f"(rc={rc}). Retrying in {delay}s (attempt "
                f"{attempt + 1}/{recovery.api_retry_max})..."
            )
            attempt += 1
            await asyncio.sleep(delay)
        elif failure == _CliFailureClass.USAGE_LIMIT:
            reset_seconds = _parse_usage_reset_seconds(stdout, stderr)
            cap_seconds = recovery.usage_limit_wait_cap_minutes * 60
            waitable = (
                reset_seconds is not None
                and reset_seconds <= cap_seconds
                and usage_wait_cycles < _USAGE_WAIT_MAX_CYCLES
            )
            if not waitable:
                reset_display = (
                    "unknown" if reset_seconds is None else f"{reset_seconds}s"
                )
                logger.error(
                    "===== FOREMAN PAUSED (usage limit) \N{EM DASH} milestone "
                    f"{milestone_number} Phase {phase} ===== reset={reset_display} "
                    f"cap={cap_seconds}s. Cursor NOT advanced; re-run the Foreman "
                    f"to resume from milestone {milestone_number}. ======"
                )
                return (rc, stdout, stderr, True)
            usage_wait_cycles += 1
            wait_seconds = reset_seconds + _USAGE_WAIT_BUFFER_SECONDS
            logger.warning(
                f"MILESTONE {milestone_number} Phase {phase} usage limit detected. "
                f"Waiting {wait_seconds}s (cycle "
                f"{usage_wait_cycles}/{_USAGE_WAIT_MAX_CYCLES})..."
            )
            await asyncio.sleep(wait_seconds)
        else:
            return (rc, stdout, stderr, False)


def _tail(text: str | None, limit: int) -> str:
    """Return the last ``limit`` characters of ``text``, ``""`` for ``None``."""
    return (text or "")[-limit:]


def _milestone_title(milestone_path: Path) -> str | None:
    """Return the title in the milestone's heading, or ``None`` if there is none."""
    try:
        text = milestone_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    match = _COMMIT_TITLE_HEADING_RE.search(text)
    if match is None:
        return None
    title = " ".join(match.group(1).replace("`", "").split())
    return title[:_COMMIT_TITLE_MAX_CHARS].strip() or None


async def _communicate_git(
    project_path: Path, argv: Tuple[str, ...]
) -> Tuple[int, str, str]:
    """Run one git command in ``project_path`` and return ``(rc, stdout, stderr)``.

    A timeout or a cancellation kills the whole process group, because a hook or
    other grandchild would keep the pipes open, and is then re-raised.
    """
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(project_path),
        start_new_session=True,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=_GIT_SUBPROCESS_TIMEOUT_SECONDS
        )
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(process.wait(), timeout=_GIT_REAP_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            pass
        raise
    return (
        process.returncode,
        (stdout or b"").decode("utf-8", errors="replace"),
        (stderr or b"").decode("utf-8", errors="replace"),
    )


async def _run_git_writer(
    project_path: Path,
    argv: Tuple[str, ...],
    what: str,
    logger: logging.Logger,
) -> Tuple[int, str, str] | None:
    """Run a git command that writes; log a hang as ``what`` and return ``None``."""
    try:
        return await _communicate_git(project_path, argv)
    except asyncio.TimeoutError:
        logger.error(
            f"{what} timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in "
            f"{project_path} \N{EM DASH} killed."
        )
        return None


async def _run_git_commit(
    project_path: Path,
    milestone_number: int,
    milestone_path: Path,
    logger: logging.Logger,
) -> Tuple[int, str]:
    """Commit the milestone's work and return ``(rc, subject)``.

    Spawn errors (``OSError``) propagate.
    """
    title = _milestone_title(milestone_path)
    subject = f"feat: MILESTONE_{milestone_number}"
    if title:
        subject = f"{subject} - {title}"

    result = await _run_git_writer(
        project_path, ("git", "add", "."), "git add", logger
    )
    if result is None:
        return (_GIT_TIMEOUT_RETURNCODE, subject)
    rc, _, stderr = result
    if rc != 0:
        logger.error(
            f"git add exited {rc} in {project_path} \N{EM DASH} no commit written. "
            f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
        )
        return (rc, subject)

    result = await _run_git_writer(
        project_path, ("git", "commit", "-m", subject), "git commit", logger
    )
    if result is None:
        return (_GIT_TIMEOUT_RETURNCODE, subject)
    rc, stdout, stderr = result
    if rc != 0:
        logger.error(
            f"git commit exited {rc} in {project_path}. "
            f"stdout_tail={_tail(stdout, _PHASE_LOG_TAIL_CHARS)!r} "
            f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
        )
    return (rc, subject)


async def _run_git_amend(
    project_path: Path,
    logger: logging.Logger,
) -> int:
    """Fold the working tree into the last commit and return git's exit code.

    Spawn errors (``OSError``) propagate.
    """
    result = await _run_git_writer(
        project_path, ("git", "add", "."), "git add", logger
    )
    if result is None:
        return _GIT_TIMEOUT_RETURNCODE
    rc, _, stderr = result
    if rc != 0:
        logger.error(
            f"git add exited {rc} in {project_path} \N{EM DASH} skipping the amend. "
            f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
        )
        return rc

    result = await _run_git_writer(
        project_path,
        ("git", "commit", "--amend", "--no-edit"),
        "git commit --amend",
        logger,
    )
    if result is None:
        return _GIT_TIMEOUT_RETURNCODE
    rc, _, stderr = result
    if rc != 0:
        logger.error(
            f"git commit --amend exited {rc} in {project_path}. "
            f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
        )
    return rc


async def _run_git_intent_to_add(project_path: Path, logger: logging.Logger) -> int:
    """Make untracked files show in ``git diff`` without staging their content.

    Returns git's exit code. Spawn errors (``OSError``) propagate.
    """
    result = await _run_git_writer(
        project_path,
        ("git", "add", "--intent-to-add", "."),
        "git add --intent-to-add",
        logger,
    )
    if result is None:
        return _GIT_TIMEOUT_RETURNCODE
    rc, _, stderr = result
    if rc != 0:
        logger.warning(
            f"git add --intent-to-add exited {rc} in {project_path} \N{EM DASH} "
            "Phase 2 runs without it. "
            f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
        )
    return rc


async def _verify_canonical_commit(
    project_path: Path, milestone_number: int
) -> Tuple[bool, str]:
    """Check that HEAD's subject names the milestone.

    Returns ``(matched, head_subject)``, or ``(False, reason)`` if git failed.
    """
    try:
        rc, stdout, stderr = await _communicate_git(
            project_path, ("git", "log", "-1", "--pretty=format:%s")
        )
    # TimeoutError is a subclass of OSError, so it is caught first.
    except asyncio.TimeoutError:
        return (
            False,
            f"git log timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in "
            f"{project_path}",
        )
    except OSError as exc:
        return (False, f"git log could not be started: {exc!r}")
    if rc != 0:
        return (False, f"git log exited {rc}: {stderr.strip()}")

    head_subject = stdout.strip()
    prefix = f"feat: MILESTONE_{milestone_number}"
    matched = head_subject == prefix or head_subject.startswith(prefix + " ")
    return (matched, head_subject)


def _build_phase1_prompt(milestone_number: int, milestone_path: Path | str) -> str:
    """Return the Implement prompt, which points at the spec without quoting it."""
    spec_path = Path(milestone_path).absolute()
    return f"""# Directive Content

Implement all technical tasks for Milestone {milestone_number}.

The milestone specification is the file at:
{spec_path}

Read that file FIRST. It is the authoritative bounding box for this work, and its content is deliberately NOT reproduced here.

# Supplementary Context

This invocation is Phase 1 (Implement) of the Two-Phase Protocol in your coding-agent persona. Follow its sub-section "Phase 1: The 'Implement' Command".

# Output Instructions

Write and run tests that verify your work, running them the way your coding-agent persona says to run tests.

Stop without committing: the engine writes this milestone's commit itself.

The retrospective, described in your persona's Retrospective Format section, belongs to Phase 2; do not write it now.

Once your Phase 1 obligations are discharged, stop. Phase 2 will be dispatched as a separate invocation.
"""


def _build_phase2_prompt(
    milestone_number: int,
    milestone_path: Path | str,
    phase1_stdout: str,
    phase1_duration: float,
) -> str:
    """Return the Finalize prompt, which carries the end of Phase 1's output."""
    spec_path = Path(milestone_path).absolute()
    tail = _tail(phase1_stdout, _PHASE1_CONTEXT_TAIL_CHARS)
    prompt = f"""# Directive Content

Finalize Milestone {milestone_number}.

The milestone specification is the file at:
{spec_path}

# Supplementary Context

This invocation is Phase 2 (Finalize) of the Two-Phase Protocol in your coding-agent persona. Follow its sub-section for Phase 2 (Finalize).

Phase 1 was a separate invocation. Its work is uncommitted in the working tree. Inspect it with `git status` and `git diff`. HEAD is the previous milestone.

Phase 1 completed in {phase1_duration:.1f}s. The end of its output follows.

```
{tail}
```

# Output Instructions

Add a new entry to the top of `.ai/RETROSPECTIVE.md`, directly below the `# Retrospective Log` title, using your persona's Retrospective Format section.

Reflect on the Phase 1 output in `Phase 1 Execution Analysis`.

If one of your persona's operator review triggers holds, end your final message with this exact line:
OPERATOR REVIEW REQUESTED: <one line>

Then stop: do NOT commit and do not stage anything. The engine writes this milestone's commit once this invocation returns.
"""
    if phase1_duration > _PHASE1_PERF_FLAG_THRESHOLD:
        prompt += (
            f"\nNOTE: Phase 1 took {phase1_duration:.1f}s (over the 300s mark). "
            "In 'Phase 1 Execution Analysis', say where the time went. If an "
            "earlier entry of this retrospective already records the same cause, "
            "cite that milestone and say only whether this one differs; do not "
            "repeat its suggestions. A long Phase 1 is expected as the suite "
            "grows and is not by itself a fault.\n"
        )
    return prompt


def _extract_operator_review(stdout: str) -> str | None:
    """Return the summary on the last operator-review line, or ``None``.

    A bare sentinel still returns a summary, so that it still pauses the run.
    """
    summary = None
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith(_OPERATOR_REVIEW_SENTINEL):
            text = stripped[len(_OPERATOR_REVIEW_SENTINEL) :].strip()
            summary = text[:_OPERATOR_REVIEW_MAX_CHARS] or "(no summary given)"
    return summary


async def _run_milestone(
    milestone_number: int,
    milestone_path: Path,
    thread_id: str,
    project_path: Path,
    model: str | None,
    phase1_model: str | None,
    phase1_model_map: dict | None,
    container_name: str | None,
    timeout: int | None,
    logger: logging.Logger,
    detail: dict,
    *,
    effort: str | None = None,
    phase1_effort: str | None = None,
) -> MilestoneStatus:
    """Run one milestone: implement, finalize, commit and verify the commit.

    ``detail`` is updated in place with the fields that say why the milestone
    paused or failed, or that an operator review was requested. No run state is
    written here. ``thread_id`` and ``container_name`` are not used.
    """
    recovery = config_loader.get_recovery_config()

    resolved_effort = resolve_phase1_effort(phase1_effort, effort)
    resolved_model = resolve_phase1_model(
        milestone_number, phase1_model, phase1_model_map, model
    )
    logger.info(
        f"MILESTONE {milestone_number} Phase 1 model={resolved_model} "
        f"effort={resolved_effort or 'default'}"
    )
    prompt = _build_phase1_prompt(milestone_number, milestone_path)
    started_at = time.monotonic()
    try:
        rc, stdout, stderr, paused = await _invoke_with_recovery(
            prompt=prompt,
            project_path=project_path,
            milestone_number=milestone_number,
            phase=1,
            model=resolved_model,
            timeout=timeout,
            recovery=recovery,
            effort=resolved_effort,
        )
    except asyncio.TimeoutError:
        duration = time.monotonic() - started_at
        logger.error(
            f"MILESTONE {milestone_number} Phase 1 TIMEOUT after {duration:.1f}s "
            f"(limit={timeout}s)"
        )
        detail["phase"] = 1
        detail["returncode"] = None
        detail["timed_out"] = True
        return MilestoneStatus.TIMEOUT
    phase1_duration = time.monotonic() - started_at
    logger.info(
        f"MILESTONE {milestone_number} Phase 1 exit_code={rc} "
        f"duration={phase1_duration:.1f}s "
        f"stdout_tail={_tail(stdout, _PHASE_LOG_TAIL_CHARS)!r} "
        f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
    )
    if paused:
        detail["phase"] = 1
        detail["returncode"] = rc
        detail["reason"] = "usage_limit_pause"
        return MilestoneStatus.PAUSED_USAGE_LIMIT
    if rc != 0:
        logger.error(
            f"MILESTONE {milestone_number} Phase 1 FAILED with exit code {rc}. "
            f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
        )
        detail["phase"] = 1
        detail["returncode"] = rc
        return MilestoneStatus.PHASE1_FAILED
    phase1_stdout = stdout

    # So that Phase 2's ``git diff`` shows the files Phase 1 created.
    try:
        await _run_git_intent_to_add(project_path, logger)
    except Exception as exc:
        logger.warning(
            f"MILESTONE {milestone_number} intent-to-add raised {exc!r} "
            "\N{EM DASH} continuing"
        )

    prompt = _build_phase2_prompt(
        milestone_number, milestone_path, phase1_stdout, phase1_duration
    )
    started_at = time.monotonic()
    try:
        rc, stdout, stderr, paused = await _invoke_with_recovery(
            prompt=prompt,
            project_path=project_path,
            milestone_number=milestone_number,
            phase=2,
            model=model,
            timeout=timeout,
            recovery=recovery,
            effort=effort,
        )
    except asyncio.TimeoutError:
        duration = time.monotonic() - started_at
        logger.error(
            f"MILESTONE {milestone_number} Phase 2 TIMEOUT after {duration:.1f}s "
            f"(limit={timeout}s)"
        )
        detail["phase"] = 2
        detail["returncode"] = None
        detail["timed_out"] = True
        return MilestoneStatus.TIMEOUT
    duration = time.monotonic() - started_at
    logger.info(
        f"MILESTONE {milestone_number} Phase 2 exit_code={rc} "
        f"duration={duration:.1f}s "
        f"stdout_tail={_tail(stdout, _PHASE_LOG_TAIL_CHARS)!r} "
        f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
    )
    if paused:
        detail["phase"] = 2
        detail["returncode"] = rc
        detail["reason"] = "usage_limit_pause"
        return MilestoneStatus.PAUSED_USAGE_LIMIT
    if rc != 0:
        logger.error(
            f"MILESTONE {milestone_number} Phase 2 FAILED with exit code {rc}. "
            f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
        )
        detail["phase"] = 2
        detail["returncode"] = rc
        return MilestoneStatus.PHASE2_FAILED

    summary = _extract_operator_review(stdout)
    if summary is not None:
        detail["operator_review"] = summary
        logger.warning(
            f"MILESTONE {milestone_number} Phase 2 requested operator review: "
            f"{summary}"
        )

    commit_rc, subject = await _run_git_commit(
        project_path, milestone_number, milestone_path, logger
    )
    if commit_rc != 0:
        logger.error(
            f"MILESTONE {milestone_number} commit FAILED with exit code {commit_rc} "
            f"(subject {subject!r}). Cursor not advanced."
        )
        detail["reason"] = "commit_failed"
        detail["phase"] = 2
        detail["returncode"] = commit_rc
        detail["expected_subject"] = subject
        return MilestoneStatus.PHASE2_FAILED
    logger.info(f"MILESTONE {milestone_number} committed: {subject}")

    commit_ok, head_subject = await _verify_canonical_commit(
        project_path, milestone_number
    )
    if not commit_ok:
        logger.error(
            "PHASE 2 COMPLETION CHECK: FAILED\n"
            f"  expected HEAD subject prefix: feat: MILESTONE_{milestone_number}\n"
            f"  actual HEAD subject: {head_subject}\n"
            "Cursor not advanced."
        )
        detail["phase"] = 2
        detail["returncode"] = -1
        detail["reason"] = "missing_canonical_commit"
        detail["written_subject"] = subject
        detail["expected_prefix"] = f"feat: MILESTONE_{milestone_number}"
        detail["head_subject"] = head_subject
        return MilestoneStatus.PHASE2_FAILED
    logger.info(f"PHASE 2 COMPLETION CHECK: PASSED (HEAD: {head_subject})")
    return MilestoneStatus.COMPLETE


async def run_foreman(
    thread_id: str,
    project_name: str,
    container_name: str | None = None,
    model: str | None = None,
    timeout: int | None = None,
    phase1_model: str | None = None,
    phase1_model_map: dict | None = None,
    effort: str | None = None,
    phase1_effort: str | None = None,
) -> int:
    """Run every unprocessed milestone of ``project_name`` in ascending order.

    Returns 0 when nothing is left to run, 1 when a milestone fails and 2 when
    the run pauses (usage limit or operator review). Raises ``ValueError`` on a
    malformed ``thread_id`` and ``FileNotFoundError`` on a missing project or
    milestones directory.
    """
    thread_uuid = str(uuid.UUID(thread_id))

    project_root = _resolve_project_root()
    project_path = project_root / "data" / project_name
    milestones_dir = project_path / ".ai" / "milestones"
    db_path = project_root / "data" / "threads.db"

    if not project_path.is_dir():
        raise FileNotFoundError(f"project directory not found: {project_path}")
    if not milestones_dir.is_dir():
        raise FileNotFoundError(f"milestones directory not found: {milestones_dir}")

    if container_name is None:
        container_name = f"{project_name}-delta-1"
    if model is None:
        model = config_loader.get_default_claude_model()
    if effort is None:
        effort = config_loader.get_default_claude_effort()

    repo = persistence.ThreadRepository(db_path=str(db_path.absolute()))
    try:
        thread = await repo.read(thread_uuid)
        if thread is None:
            logger.warning(
                f"thread {thread_uuid} not found in {db_path} \N{EM DASH} seeding a "
                "new row (no Plan CLI seed for this UUID)"
            )
            thread = await repo.create(uuid=thread_uuid)

        # A review at or below the cursor was acknowledged by this re-run.
        entry = _read_operator_review(project_path)
        cursor = _read_cursor(project_path)
        if entry is not None and cursor is not None and entry["milestone"] <= cursor:
            logger.info(
                "Resuming past operator review requested at milestone "
                f"{entry['milestone']}"
            )
            state = _read_state(project_path)
            state.pop("operator_review", None)
            _write_state(project_path, state)

        milestones = discover_milestones(milestones_dir, project_path=project_path)
        if not milestones:
            print("No unprocessed milestones found. Exiting.", flush=True)
            return 0

        for milestone_number, milestone_path in milestones:
            await observability.log_event(
                project_path=str(project_path),
                thread_id=thread_uuid,
                event_type=observability.MILESTONE_START,
                payload={
                    "milestone_index": milestone_number,
                    "milestone_name": milestone_path.stem,
                    "container": container_name,
                    "model": model,
                    "phase1_model": resolve_phase1_model(
                        milestone_number, phase1_model, phase1_model_map, model
                    ),
                    "effort": effort,
                    "phase1_effort": resolve_phase1_effort(phase1_effort, effort),
                },
            )
            started_at = time.monotonic()

            detail: dict = {}
            status = await _run_milestone(
                milestone_number,
                milestone_path,
                thread_uuid,
                project_path,
                model,
                phase1_model,
                phase1_model_map,
                container_name,
                timeout,
                logger,
                detail,
                effort=effort,
                phase1_effort=phase1_effort,
            )
            duration_seconds = round(time.monotonic() - started_at, 2)

            await observability.log_event(
                project_path=str(project_path),
                thread_id=thread_uuid,
                event_type=observability.MILESTONE_END,
                payload={
                    "milestone_index": milestone_number,
                    "milestone_name": milestone_path.stem,
                    "status": status.value,
                    "duration_seconds": duration_seconds,
                    **detail,
                },
            )

            if status == MilestoneStatus.PAUSED_USAGE_LIMIT:
                thread.status = MilestoneStatus.PAUSED_USAGE_LIMIT.value
                await repo.update(thread)
                return 2
            if status in (
                MilestoneStatus.PHASE1_FAILED,
                MilestoneStatus.PHASE2_FAILED,
                MilestoneStatus.TIMEOUT,
            ):
                thread.status = status.value
                await repo.update(thread)
                return 1

            # The cursor is written first so the amended commit carries it.
            state = _read_state(project_path)
            state["last_processed_milestone"] = milestone_number
            _write_state(project_path, state)

            try:
                rc = await _run_git_amend(project_path, logger)
                if rc != 0:
                    logger.warning(
                        f"commit amendment for milestone {milestone_number} exited "
                        f"{rc} \N{EM DASH} continuing"
                    )
            except Exception as exc:
                logger.warning(
                    f"commit amendment for milestone {milestone_number} raised "
                    f"{exc!r} \N{EM DASH} continuing"
                )

            thread.status = MilestoneStatus.COMPLETE.value
            await repo.update(thread)

            if detail.get("operator_review") is not None:
                state = _read_state(project_path)
                state["operator_review"] = {
                    "milestone": milestone_number,
                    "summary": detail["operator_review"],
                }
                _write_state(project_path, state)
                logger.error(
                    "===== FOREMAN PAUSED (operator review) \N{EM DASH} milestone "
                    f"{milestone_number} ===== {detail['operator_review']}. "
                    f"Milestone {milestone_number} is committed and the cursor "
                    "advanced; read .ai/RETROSPECTIVE.md \N{SECTION SIGN} "
                    '"Operator Review Requested" for milestone '
                    f"{milestone_number}, act, and re-run the Foreman to resume from "
                    f"milestone {milestone_number + 1}. ======"
                )
                return 2

        return 0
    finally:
        await repo.close()
