"""Foreman engine core: milestone discovery, run state and the orchestration loop.

Library-only; the command line lives in the orchestrator's ``scripts`` directory.
The Foreman runs on the host, and one Foreman at a time works on a build.
"""

import asyncio
import fcntl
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
_STATE_FILENAME = "foreman_state.json"
_CURSOR_KEY = "last_processed_milestone"
_REVIEW_KEY = "operator_review"
# The line with which Phase 2 asks for the operator, and how much of it is kept.
_REVIEW_SENTINEL = "OPERATOR REVIEW REQUESTED:"
_REVIEW_SUMMARY_MAX_CHARS = 300

# Build recovery: how a failed phase call is classified, retried or waited out.
_CLI_CLASSIFY_STDOUT_TAIL_CHARS = 500
_USAGE_WAIT_BUFFER_SECONDS = 15
_USAGE_WAIT_MAX_CYCLES = 2
_CODING_PERSONA_RELPATH = Path("blueprints") / "personas" / "CLAUDE_CODING_AGENT.md"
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
# Both are matched on the line that holds a numeric signature. The first ends the
# text before the number (``\Z``, never ``$``); the second starts the text after it.
_NOT_A_STATUS_BEFORE_RE = re.compile(
    r"(?:[\w.]"  # part of a longer word or number
    r"|(?<!\w)lines? "  # a source line, spelled out
    r"|[\w/-]\.[A-Za-z0-9]+:(?:\d+:)?"  # a source line after a file name
    r")\Z"
)
_NOT_A_STATUS_AFTER_RE = re.compile(
    r"\w|\.\d|[ \t]+(?:passed|failed|skipped|deselected)"
)
# Engine git calls: their bounds, the commit subject and the logged output tails.
_GIT_SUBPROCESS_TIMEOUT_SECONDS = 10
_GIT_REAP_TIMEOUT_SECONDS = 2
_GIT_TIMEOUT_RETURNCODE = 124  # as timeout(1) reports it; git never exits with it
_COMMIT_TITLE_MAX_CHARS = 60
_COMMIT_TITLE_HEADING_RE = re.compile(
    r"^#{2,4}[ \t]+Milestone[ \t]+\d+[ \t]*[:\-—][ \t]*([^\n]+)$", re.MULTILINE
)
_PHASE_LOG_TAIL_CHARS = 500
# Phase prompts: how much Phase 1 output Phase 2 sees, and when Phase 1 counts as long.
_PHASE1_CONTEXT_TAIL_CHARS = 4000
_PHASE1_PERF_FLAG_THRESHOLD = 300.0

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
# Tuple order is precedence. Retry-After is an HTTP header defined in seconds.
_USAGE_RESET_PATTERNS = (
    re.compile(
        r"retry[- ]after[:\s]+(\d+)\s*(s|sec|secs|seconds)?\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:try again|resets?|available|reset)\s+in\s+(\d+)\s*"
        rf"({_UNIT_ALTERNATION})\b",
        re.IGNORECASE,
    ),
)


class MilestoneStatus(str, Enum):
    """Outcome of one milestone; ``PAUSED_USAGE_LIMIT`` is resumable, not a failure."""

    COMPLETE = "complete"
    PHASE1_FAILED = "phase1_failed"
    PHASE2_FAILED = "phase2_failed"
    TIMEOUT = "timeout"
    PAUSED_USAGE_LIMIT = "paused_usage_limit"


class _CliFailureClass(str, Enum):
    """Why a phase's CLI call exited non-zero, as far as its output tells."""

    TRANSIENT_API = "transient_api"
    USAGE_LIMIT = "usage_limit"
    FATAL = "fatal"


def _app_root_exists() -> bool:
    """Say whether the container root ``/app`` is present."""
    return Path("/app").exists()


def _resolve_project_root() -> Path:
    """Return the framework root: environment, then ``/app``, then the cwd."""
    root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if root:
        return Path(root)
    if _app_root_exists():
        return Path("/app")
    return Path.cwd()


def discover_milestones(
    milestones_dir: Path, project_path: Path | None = None
) -> List[Tuple[int, Path]]:
    """Return ``(number, path)`` for each milestone file, in ascending order.

    With ``project_path``, milestones at or below its recorded cursor are left out.
    """
    milestones = []
    for entry in milestones_dir.iterdir():
        match = _MILESTONE_FILE_RE.fullmatch(entry.name)
        if match:
            milestones.append((int(match.group(1)), entry))
    milestones.sort()

    if project_path is not None:
        cursor = _read_cursor(project_path)
        if cursor is not None:
            milestones = [item for item in milestones if item[0] > cursor]
    return milestones


def _read_state(project_path: Path) -> dict:
    """Return the run state, ``{}`` when there is none or it is not an object.

    Raises ``json.JSONDecodeError`` for a file that is not valid JSON.
    """
    state_path = project_path / ".ai" / _STATE_FILENAME
    if not state_path.exists():
        return {}
    with open(state_path, encoding="utf-8") as handle:
        state = json.load(handle)
    return state if isinstance(state, dict) else {}


def _write_state(project_path: Path, state: dict) -> None:
    """Replace the run state atomically."""
    state_dir = project_path / ".ai"
    state_dir.mkdir(parents=True, exist_ok=True)
    temp_path = state_dir / f"{_STATE_FILENAME}.tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(state, indent=2) + "\n")
    os.replace(temp_path, state_dir / _STATE_FILENAME)


def _is_milestone_number(value: object) -> bool:
    """Say whether ``value`` is an integer; ``bool`` does not count."""
    return isinstance(value, int) and not isinstance(value, bool)


def _read_cursor(project_path: Path) -> int | None:
    """Return the last processed milestone number, or ``None``."""
    value = _read_state(project_path).get(_CURSOR_KEY)
    return value if _is_milestone_number(value) else None


def _read_operator_review(project_path: Path) -> dict | None:
    """Return the pending operator-review entry, or ``None`` if absent or malformed."""
    entry = _read_state(project_path).get(_REVIEW_KEY)
    if isinstance(entry, dict) and _is_milestone_number(entry.get("milestone")):
        return entry
    return None


def resolve_phase1_model(
    milestone_number: int,
    phase1_model: str | None = None,
    phase1_model_map: dict | None = None,
    model: str | None = None,
) -> str | None:
    """Pick the Phase 1 model: map entry, map default, phase-1 model, run model."""
    if phase1_model_map is not None:
        for key in (milestone_number, "default"):
            mapped = phase1_model_map.get(key)
            if mapped is not None:
                return mapped
    return phase1_model if phase1_model is not None else model


def resolve_phase1_effort(
    phase1_effort: str | None = None, effort: str | None = None
) -> str | None:
    """Pick the Phase 1 effort: the phase-1 value, else the run value."""
    return phase1_effort if phase1_effort is not None else effort


def _cli_haystack(stdout: str, stderr: str) -> str:
    """Return ``stderr`` and the tail of ``stdout``, lowercased, for matching."""
    return f"{stderr}\n{stdout[-_CLI_CLASSIFY_STDOUT_TAIL_CHARS:]}".lower()


def _signature_matches(signature: str, haystack: str) -> bool:
    """Say whether ``haystack`` holds ``signature``.

    A phrase matches anywhere. A number matches only as a status code by itself,
    not as part of another number, a test count or a source line.
    """
    number = signature.rstrip()
    if not number.isdigit():
        return signature in haystack
    for match in re.finditer(re.escape(signature), haystack):
        start = match.start()
        line_start = haystack.rfind("\n", 0, start) + 1
        if _NOT_A_STATUS_BEFORE_RE.search(haystack, line_start, start):
            continue
        if _NOT_A_STATUS_AFTER_RE.match(haystack, start + len(number)):
            continue
        return True
    return False


def classify_cli_failure(returncode: int, stdout: str, stderr: str) -> _CliFailureClass:
    """Classify one CLI result; a usage limit outranks a transient API error.

    An exit code of ``0`` and output that matches no signature are ``FATAL``.
    """
    if returncode == 0:
        return _CliFailureClass.FATAL
    haystack = _cli_haystack(stdout, stderr)
    for signatures, failure in (
        (_CLI_USAGE_LIMIT_SIGNATURES, _CliFailureClass.USAGE_LIMIT),
        (_CLI_TRANSIENT_API_SIGNATURES, _CliFailureClass.TRANSIENT_API),
    ):
        if any(_signature_matches(signature, haystack) for signature in signatures):
            return failure
    return _CliFailureClass.FATAL


def _parse_usage_reset_seconds(stdout: str, stderr: str = "") -> int | None:
    """Return the seconds until a usage limit resets, or ``None``.

    Only a duration that follows a trigger phrase counts. Absolute clock times
    are out of scope: ``None`` leads to a pause that a later run resumes from.
    """
    haystack = _cli_haystack(stdout, stderr)
    for pattern in _USAGE_RESET_PATTERNS:
        match = pattern.search(haystack)
        if match:
            amount, unit = match.groups()
            multiplier = 1 if unit is None else _UNIT_SECONDS[unit.lower()]
            return int(amount) * multiplier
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

    Returns ``(returncode, stdout, stderr, paused)``. ``paused`` is true only for
    a usage limit that cannot be waited out. ``FileNotFoundError`` (no persona
    file) and ``asyncio.TimeoutError`` propagate.
    """
    # Separate budgets: neither is reset when the failure class changes.
    attempt = 0
    usage_wait_cycles = 0

    while True:
        returncode, stdout, stderr = await tools.invoke_claude_cli(
            prompt=prompt,
            project_path=str(project_path),
            model=model,
            timeout=timeout,
            effort=effort,
            persona_file=str(Path(project_path) / _CODING_PERSONA_RELPATH),
        )
        if returncode == 0:
            return returncode, stdout, stderr, False

        failure = classify_cli_failure(returncode, stdout, stderr)
        if failure == _CliFailureClass.FATAL:
            return returncode, stdout, stderr, False

        if failure == _CliFailureClass.TRANSIENT_API:
            if attempt >= recovery.api_retry_max:
                return returncode, stdout, stderr, False
            delay = recovery.api_retry_base_delay_seconds * (3**attempt)
            logger.warning(
                f"MILESTONE {milestone_number} Phase {phase} transient API error "
                f"(rc={returncode}). Retrying in {delay}s "
                f"(attempt {attempt + 1}/{recovery.api_retry_max})..."
            )
            await asyncio.sleep(delay)
            attempt += 1
            continue

        reset_seconds = _parse_usage_reset_seconds(stdout, stderr)
        cap_seconds = recovery.usage_limit_wait_cap_minutes * 60
        if (
            reset_seconds is not None
            and reset_seconds <= cap_seconds
            and usage_wait_cycles < _USAGE_WAIT_MAX_CYCLES
        ):
            usage_wait_cycles += 1
            wait_seconds = reset_seconds + _USAGE_WAIT_BUFFER_SECONDS
            logger.warning(
                f"MILESTONE {milestone_number} Phase {phase} usage limit detected. "
                f"Waiting {wait_seconds}s "
                f"(cycle {usage_wait_cycles}/{_USAGE_WAIT_MAX_CYCLES})..."
            )
            await asyncio.sleep(wait_seconds)
            continue

        reset_display = "unknown" if reset_seconds is None else f"{reset_seconds}s"
        logger.error(
            "===== FOREMAN PAUSED (usage limit) \N{EM DASH} "
            f"milestone {milestone_number} Phase {phase} ===== "
            f"reset={reset_display} cap={cap_seconds}s. Cursor NOT advanced; "
            f"re-run the Foreman to resume from milestone {milestone_number}. ======"
        )
        return returncode, stdout, stderr, True


def _extract_operator_review(stdout: str) -> str | None:
    """Return the summary on the last operator-review line, or ``None``.

    Only a line that starts with the sentinel, indentation aside, counts.
    """
    summary = None
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith(_REVIEW_SENTINEL):
            summary = stripped[len(_REVIEW_SENTINEL) :].strip()
    if summary is None:
        return None
    # A bare sentinel still has to pause the run.
    return summary[:_REVIEW_SUMMARY_MAX_CHARS] or "(no summary given)"


async def _run_phase(
    prompt: str,
    *,
    project_path: Path,
    milestone_number: int,
    phase: int,
    model: str | None,
    effort: str | None,
    timeout: int | None,
    recovery: config_loader.RecoveryConfig,
    logger: logging.Logger,
    detail: dict,
) -> Tuple[MilestoneStatus | None, str, float]:
    """Run one phase, log how it ended and fill ``detail`` if it did not succeed.

    Returns ``(status, stdout, duration)``; ``status`` is ``None`` for a green
    phase, else the status that ends the milestone.
    """
    started_at = time.monotonic()
    try:
        returncode, stdout, stderr, paused = await _invoke_with_recovery(
            prompt,
            project_path=project_path,
            milestone_number=milestone_number,
            phase=phase,
            model=model,
            timeout=timeout,
            recovery=recovery,
            effort=effort,
        )
    except asyncio.TimeoutError:
        # No result line: there is no exit code and no output to report.
        duration = time.monotonic() - started_at
        logger.error(
            f"MILESTONE {milestone_number} Phase {phase} TIMEOUT after "
            f"{duration:.1f}s (limit={timeout}s)"
        )
        detail.update({"phase": phase, "returncode": None, "timed_out": True})
        return MilestoneStatus.TIMEOUT, "", duration
    duration = time.monotonic() - started_at

    logger.info(
        f"MILESTONE {milestone_number} Phase {phase} exit_code={returncode} "
        f"duration={duration:.1f}s "
        f"stdout_tail={_tail(stdout, _PHASE_LOG_TAIL_CHARS)!r} "
        f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
    )

    if paused:
        detail.update(
            {"phase": phase, "returncode": returncode, "reason": "usage_limit_pause"}
        )
        return MilestoneStatus.PAUSED_USAGE_LIMIT, stdout, duration
    if returncode != 0:
        logger.error(
            f"MILESTONE {milestone_number} Phase {phase} FAILED with exit code "
            f"{returncode}. stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
        )
        detail.update({"phase": phase, "returncode": returncode})
        failed = (
            MilestoneStatus.PHASE1_FAILED
            if phase == 1
            else MilestoneStatus.PHASE2_FAILED
        )
        return failed, stdout, duration
    return None, stdout, duration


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
    """Run both phases of one milestone, commit it and check the commit.

    ``detail`` is filled in place with why a milestone did not complete, and with
    any operator review Phase 2 asked for. The cursor and the run state are the
    caller's.
    """
    resolved_model = resolve_phase1_model(
        milestone_number, phase1_model, phase1_model_map, model
    )
    resolved_effort = resolve_phase1_effort(phase1_effort, effort)
    recovery = config_loader.get_recovery_config()
    logger.info(
        f"MILESTONE {milestone_number} Phase 1 model={resolved_model} "
        f"effort={resolved_effort or 'default'}"
    )

    status, phase1_stdout, phase1_duration = await _run_phase(
        _build_phase1_prompt(milestone_number, milestone_path),
        project_path=project_path,
        milestone_number=milestone_number,
        phase=1,
        model=resolved_model,
        effort=resolved_effort,
        timeout=timeout,
        recovery=recovery,
        logger=logger,
        detail=detail,
    )
    if status is not None:
        return status

    try:
        await _run_git_intent_to_add(project_path, logger)
    except Exception as exc:
        logger.warning(
            f"MILESTONE {milestone_number} intent-to-add raised {exc!r} "
            "\N{EM DASH} continuing"
        )

    status, phase2_stdout, _ = await _run_phase(
        _build_phase2_prompt(
            milestone_number, milestone_path, phase1_stdout, phase1_duration
        ),
        project_path=project_path,
        milestone_number=milestone_number,
        phase=2,
        model=model,
        effort=effort,
        timeout=timeout,
        recovery=recovery,
        logger=logger,
        detail=detail,
    )
    if status is not None:
        return status

    summary = _extract_operator_review(phase2_stdout)
    if summary is not None:
        detail["operator_review"] = summary
        logger.warning(
            f"MILESTONE {milestone_number} Phase 2 requested operator review: "
            f"{summary}"
        )

    returncode, subject = await _run_git_commit(
        project_path, milestone_number, milestone_path, logger
    )
    if returncode != 0:
        detail.update(
            {
                "reason": "commit_failed",
                "phase": 2,
                "returncode": returncode,
                "expected_subject": subject,
            }
        )
        logger.error(
            f"MILESTONE {milestone_number} commit FAILED with exit code {returncode} "
            f"(subject {subject!r}). Cursor not advanced."
        )
        return MilestoneStatus.PHASE2_FAILED
    logger.info(f"MILESTONE {milestone_number} committed: {subject}")

    commit_ok, head_subject = await _verify_canonical_commit(
        project_path, milestone_number
    )
    if not commit_ok:
        expected_prefix = f"feat: MILESTONE_{milestone_number}"
        detail.update(
            {
                "phase": 2,
                "returncode": -1,
                "reason": "missing_canonical_commit",
                "written_subject": subject,
                "expected_prefix": expected_prefix,
                "head_subject": head_subject,
            }
        )
        logger.error(
            "PHASE 2 COMPLETION CHECK: FAILED\n"
            f"  expected HEAD subject prefix: {expected_prefix}\n"
            f"  actual HEAD subject: {head_subject}\n"
            "Cursor not advanced."
        )
        return MilestoneStatus.PHASE2_FAILED
    logger.info(f"PHASE 2 COMPLETION CHECK: PASSED (HEAD: {head_subject})")
    return MilestoneStatus.COMPLETE


def _tail(text: str | None, limit: int) -> str:
    """Return the last ``limit`` characters of ``text``; ``""`` for ``None``."""
    return (text or "")[-limit:]


def _milestone_title(milestone_path: Path) -> str | None:
    """Return the title in the spec's milestone heading, or ``None``."""
    try:
        # Strict: a replacement character must not reach a commit subject.
        text = milestone_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    match = _COMMIT_TITLE_HEADING_RE.search(text)
    if match is None:
        return None
    title = " ".join(match.group(1).replace("`", "").split())
    return title[:_COMMIT_TITLE_MAX_CHARS].strip() or None


async def _run_git(project_path: Path, *args: str) -> Tuple[int, str, str]:
    """Run one git command; return ``(returncode, stdout, stderr)``.

    On a hang or a cancellation the process group is killed, so that no
    grandchild outlives the call, and the error is re-raised. A spawn
    ``OSError`` propagates.
    """
    process = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(project_path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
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
    what: str, project_path: Path, logger: logging.Logger, *args: str
) -> Tuple[int, str, str]:
    """Run ``_run_git`` for a call that changes the repository.

    A hang is logged under the name ``what`` and reported as
    ``_GIT_TIMEOUT_RETURNCODE``, which the caller must not log a second time.
    """
    try:
        return await _run_git(project_path, *args)
    except asyncio.TimeoutError:
        logger.error(
            f"{what} timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in "
            f"{project_path} \N{EM DASH} killed."
        )
        return _GIT_TIMEOUT_RETURNCODE, "", ""


async def _run_git_commit(
    project_path: Path,
    milestone_number: int,
    milestone_path: Path,
    logger: logging.Logger,
) -> Tuple[int, str]:
    """Commit the whole working tree as the milestone's commit.

    Returns ``(returncode, subject)``; the subject is the one it would have
    committed when a git call fails.
    """
    subject = f"feat: MILESTONE_{milestone_number}"
    title = _milestone_title(milestone_path)
    if title:
        subject = f"{subject} - {title}"

    returncode, _, stderr = await _run_git_writer(
        "git add", project_path, logger, "add", "."
    )
    if returncode != 0:
        if returncode != _GIT_TIMEOUT_RETURNCODE:
            logger.error(
                f"git add exited {returncode} in {project_path} \N{EM DASH} no "
                f"commit written. stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
            )
        return returncode, subject

    returncode, stdout, stderr = await _run_git_writer(
        "git commit", project_path, logger, "commit", "-m", subject
    )
    if returncode not in (0, _GIT_TIMEOUT_RETURNCODE):
        logger.error(
            f"git commit exited {returncode} in {project_path}. "
            f"stdout_tail={_tail(stdout, _PHASE_LOG_TAIL_CHARS)!r} "
            f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
        )
    return returncode, subject


async def _run_git_intent_to_add(project_path: Path, logger: logging.Logger) -> int:
    """Make untracked files show in ``git diff``, staging none of their content."""
    returncode, _, stderr = await _run_git_writer(
        "git add --intent-to-add",
        project_path,
        logger,
        "add",
        "--intent-to-add",
        ".",
    )
    if returncode not in (0, _GIT_TIMEOUT_RETURNCODE):
        logger.warning(
            f"git add --intent-to-add exited {returncode} in {project_path} "
            "\N{EM DASH} Phase 2 runs without it. "
            f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
        )
    return returncode


async def _run_git_amend(project_path: Path, logger: logging.Logger) -> int:
    """Amend the milestone commit with the run state; return the exit code."""
    returncode, _, stderr = await _run_git_writer(
        "git add", project_path, logger, "add", "."
    )
    if returncode != 0:
        if returncode != _GIT_TIMEOUT_RETURNCODE:
            logger.error(
                f"git add exited {returncode} in {project_path} \N{EM DASH} skipping "
                f"the amend. stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
            )
        return returncode

    returncode, _, stderr = await _run_git_writer(
        "git commit --amend", project_path, logger, "commit", "--amend", "--no-edit"
    )
    if returncode not in (0, _GIT_TIMEOUT_RETURNCODE):
        logger.error(
            f"git commit --amend exited {returncode} in {project_path}. "
            f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
        )
    return returncode


async def _verify_canonical_commit(
    project_path: Path, milestone_number: int
) -> Tuple[bool, str]:
    """Check that HEAD's subject is the milestone's.

    Returns ``(matched, subject)``, or ``(False, reason)`` when HEAD's subject
    cannot be read.
    """
    try:
        returncode, stdout, stderr = await _run_git(
            project_path, "log", "-1", "--pretty=format:%s"
        )
    # TimeoutError is an OSError subclass, so it has to be caught first.
    except asyncio.TimeoutError:
        return False, (
            f"git log timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in "
            f"{project_path}"
        )
    except OSError as exc:
        return False, f"git log could not be started: {exc!r}"
    if returncode != 0:
        return False, f"git log exited {returncode}: {stderr.strip()}"
    head_subject = stdout.strip()
    prefix = f"feat: MILESTONE_{milestone_number}"
    matched = head_subject == prefix or head_subject.startswith(prefix + " ")
    return matched, head_subject


def _build_phase1_prompt(milestone_number: int, milestone_path: Path) -> str:
    """Return the Phase 1 (Implement) prompt; it points at the spec, never inlines it."""
    spec_path = Path(milestone_path).absolute()
    return f"""# Directive Content

Implement all technical tasks for Milestone {milestone_number}.

The milestone specification is the file at:
{spec_path}

Read that file first. It is the authoritative bounding box for this
work, and its content is deliberately NOT reproduced here.

# Supplementary Context

This invocation is Phase 1 (Implement) of the
Two-Phase Milestone Execution Protocol in your coding-agent persona.
Follow that protocol's "Phase 1: The 'Implement' Command" sub-section exactly.

# Output Instructions

Implement Milestone {milestone_number}'s technical tasks, then write
and run tests that verify your work, running them the way your persona says to run tests.
Stop without committing: the engine writes this milestone's commit itself.
The retrospective, described in your persona's Retrospective Format section,
belongs to Phase 2: do not write it now.
Discharge Phase 1's obligations under the Two-Phase Protocol and then stop;
Phase 2 is dispatched as a separate invocation."""


def _build_phase2_prompt(
    milestone_number: int,
    milestone_path: Path,
    phase1_stdout: str,
    phase1_duration: float,
) -> str:
    """Return the Phase 2 (Finalize) prompt, carrying the tail of Phase 1's output.

    A Phase 1 longer than the threshold adds a note, which is always the last line.
    """
    spec_path = Path(milestone_path).absolute()
    tail = _tail(phase1_stdout, _PHASE1_CONTEXT_TAIL_CHARS)
    prompt = f"""# Directive Content

Finalize Milestone {milestone_number}.

The milestone specification is the file at:
{spec_path}

# Supplementary Context

This invocation is Phase 2 (Finalize) of the
Two-Phase Milestone Execution Protocol in your coding-agent persona.
Follow that protocol's Phase 2 sub-section exactly.

Phase 1 was a separate invocation.
Its work is uncommitted in the working tree: inspect it with `git status` and `git diff`.
HEAD is the previous milestone.

Phase 1 completed in {phase1_duration:.1f}s. The trailing output of Phase 1 was:

```
{tail}
```

# Output Instructions

Add a new entry to the top of `.ai/RETROSPECTIVE.md`,
directly below the `# Retrospective Log` title, using
your persona's Retrospective Format section.
Reflect on the Phase 1 output above in the entry's `Phase 1 Execution Analysis` section.
If one of the persona's operator-review triggers holds, end your final message with the
`OPERATOR REVIEW REQUESTED: <one line>` sentinel line.

Then stop: do NOT commit and do not stage anything.
The engine writes this milestone's commit once this invocation returns."""

    if phase1_duration > _PHASE1_PERF_FLAG_THRESHOLD:
        prompt += (
            f"\nNOTE: Phase 1 took {phase1_duration:.1f}s (over the 300s mark). "
            "In 'Phase 1 Execution Analysis', say where the time went. "
            "If an earlier entry of this retrospective already records the same "
            "cause, cite that milestone and say only whether this one differs; "
            "do not repeat its suggestions. A long Phase 1 is expected as the "
            "suite grows and is not by itself a fault."
        )
    return prompt


def _acquire_build_lock(project_path: Path) -> int | None:
    """Lock the build directory; return its descriptor, or ``None`` if it is held.

    Closing the descriptor releases the lock, as does the death of the process.
    """
    descriptor = os.open(project_path, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        return None
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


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
    """Run every unprocessed milestone of one build, in ascending order.

    Returns:
        ``0`` when nothing is left to do, ``1`` on a failed milestone or when
        another Foreman holds the build, ``2`` on a resumable pause (usage limit
        or operator review).

    Raises:
        ValueError: ``thread_id`` is not a UUID.
        FileNotFoundError: The project or milestones directory is missing.
        json.JSONDecodeError: The run state file is corrupt.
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

    # Resolved once, so that every phase of the run uses the same values.
    if model is None:
        model = config_loader.get_default_claude_model()
    if effort is None:
        effort = config_loader.get_default_claude_effort()

    lock = _acquire_build_lock(project_path)
    if lock is None:
        logger.error(f"a Foreman is already running {project_name}")
        return 1

    try:
        repo = persistence.ThreadRepository(db_path=str(db_path.absolute()))
        try:
            thread = await repo.read(thread_uuid)
            if thread is None:
                logger.warning(
                    f"thread {thread_uuid} not found in {db_path} \N{EM DASH} "
                    "seeding a new row (no Plan CLI seed for this UUID)"
                )
                thread = await repo.create(uuid=thread_uuid)

            # Before discovery, so a review of the last milestone is cleared too.
            if (
                (entry := _read_operator_review(project_path)) is not None
                and (cursor := _read_cursor(project_path)) is not None
                and entry["milestone"] <= cursor
            ):
                logger.info(
                    "Resuming past operator review requested at milestone "
                    f"{entry['milestone']}"
                )
                state = _read_state(project_path)
                del state[_REVIEW_KEY]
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

                if status != MilestoneStatus.COMPLETE:
                    thread.status = status.value
                    await repo.update(thread)
                    # A usage-limit pause is resumable, so it is not a failure.
                    if status == MilestoneStatus.PAUSED_USAGE_LIMIT:
                        return 2
                    return 1

                # The cursor is written before the amend, so that the milestone's
                # commit carries it.
                state = _read_state(project_path)
                state[_CURSOR_KEY] = milestone_number
                _write_state(project_path, state)

                try:
                    returncode = await _run_git_amend(project_path, logger)
                    if returncode != 0:
                        logger.warning(
                            f"commit amendment for milestone {milestone_number} "
                            f"exited {returncode} \N{EM DASH} continuing"
                        )
                except Exception as exc:
                    logger.warning(
                        f"commit amendment for milestone {milestone_number} "
                        f"raised {exc!r} \N{EM DASH} continuing"
                    )

                thread.status = MilestoneStatus.COMPLETE.value
                await repo.update(thread)

                summary = detail.get("operator_review")
                if summary is not None:
                    state = _read_state(project_path)
                    state[_REVIEW_KEY] = {
                        "milestone": milestone_number,
                        "summary": summary,
                    }
                    _write_state(project_path, state)
                    logger.error(
                        "===== FOREMAN PAUSED (operator review) \N{EM DASH} "
                        f"milestone {milestone_number} ===== {summary}. "
                        f"Milestone {milestone_number} is committed and the cursor "
                        "advanced; read .ai/RETROSPECTIVE.md \N{SECTION SIGN} "
                        '"Operator Review Requested" for milestone '
                        f"{milestone_number}, act, and re-run the Foreman to resume "
                        f"from milestone {milestone_number + 1}. ======"
                    )
                    return 2

            return 0
        finally:
            await repo.close()
    finally:
        os.close(lock)
