"""Foreman execution engine: milestone discovery, cursor state, the run loop,
build recovery for CLI calls and the engine's own git calls.

Library only: there is no command line entry point here.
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

# C-012: always applied with `fullmatch`, because `$` also matches before a final newline.
_MILESTONE_FILE_RE = re.compile(r"^MILESTONE_(\d+)\.md$")


class MilestoneStatus(str, Enum):
    COMPLETE = "complete"
    PHASE1_FAILED = "phase1_failed"
    PHASE2_FAILED = "phase2_failed"
    TIMEOUT = "timeout"
    PAUSED_USAGE_LIMIT = "paused_usage_limit"


class _CliFailureClass(str, Enum):
    TRANSIENT_API = "transient_api"
    USAGE_LIMIT = "usage_limit"
    FATAL = "fatal"


# Only the end of stdout is read: it holds the agent's own prose, which may quote
# any of the signatures below.
_CLI_CLASSIFY_STDOUT_TAIL_CHARS = 500

# Matched before the transient signatures, so no bare "reset": it would claim
# "connection reset by peer".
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

# A file and line reference or the word "line", ending where a number begins. One
# name character before the dot is enough to prove there is a name.
_SOURCE_LINE_PREFIX_RE = re.compile(
    r"(?:lines? |[\w\-/]\.[A-Za-z0-9]+:(?:\d+:)?)\Z"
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

# Each captures (amount, unit) and needs a trigger phrase, so a test duration is
# never read as a wait. Tuple order is precedence.
_USAGE_RESET_PATTERNS = (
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
_PHASE1_CONTEXT_TAIL_CHARS: int = 4000
_PHASE1_PERF_FLAG_THRESHOLD: float = 300.0
_OPERATOR_REVIEW_SENTINEL = "OPERATOR REVIEW REQUESTED:"
_OPERATOR_REVIEW_MAX_CHARS = 300
# `[ \t]`, never `\s`: a titleless heading must not take the next line as its title.
_COMMIT_TITLE_HEADING_RE = re.compile(
    r"^#{2,4}[ \t]+Milestone[ \t]+\d+[ \t]*[:\-—][ \t]*([^\n]+)$", re.MULTILINE
)


def _cli_haystack(stdout: str, stderr: str) -> str:
    return f"{stderr}\n{stdout[-_CLI_CLASSIFY_STDOUT_TAIL_CHARS:]}"


def _has_status_code(haystack: str, signature: str) -> bool:
    """Tell whether a numeric signature occurs as a status code by itself.

    A digit run inside a larger token, a test count or a source line number is
    passed over, and the next occurrence is read.
    """
    number = signature.rstrip()
    trailing = re.escape(signature[len(number) :])
    pattern = (
        rf"(?<![\w.]){number}(?!\w|\.\d)"
        rf"(?![ \t]*(?:passed|failed|skipped|deselected)\b)"
        rf"(?={trailing})"
    )
    return any(
        not _SOURCE_LINE_PREFIX_RE.search(haystack[: match.start()])
        for match in re.finditer(pattern, haystack)
    )


def _matches_any(haystack: str, signatures: Tuple[str, ...]) -> bool:
    return any(
        _has_status_code(haystack, signature)
        if signature.rstrip().isdigit()
        else signature in haystack
        for signature in signatures
    )


def classify_cli_failure(returncode: int, stdout: str, stderr: str) -> _CliFailureClass:
    """Classify a CLI result; a zero exit and an unrecognized failure are FATAL."""
    if returncode == 0:
        return _CliFailureClass.FATAL
    haystack = _cli_haystack(stdout, stderr).lower()
    if _matches_any(haystack, _CLI_USAGE_LIMIT_SIGNATURES):
        return _CliFailureClass.USAGE_LIMIT
    if _matches_any(haystack, _CLI_TRANSIENT_API_SIGNATURES):
        return _CliFailureClass.TRANSIENT_API
    return _CliFailureClass.FATAL


def _parse_usage_reset_seconds(stdout: str, stderr: str = "") -> int | None:
    """Return the seconds until the usage limit resets, or None when not stated.

    Absolute clock times are out of scope: None leads to a resumable pause.
    """
    haystack = _cli_haystack(stdout, stderr)
    for pattern in _USAGE_RESET_PATTERNS:
        match = pattern.search(haystack)
        if match:
            amount, unit = match.group(1), match.group(2)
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
    """Run the CLI, retrying transient API errors and waiting out short usage limits.

    Returns (exit code, stdout, stderr, paused). `paused` means a usage limit that
    cannot be waited out. A timeout or a missing persona file propagates.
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
        failure = classify_cli_failure(rc, stdout, stderr)

        if failure is _CliFailureClass.TRANSIENT_API:
            if attempt >= recovery.api_retry_max:
                return rc, stdout, stderr, False
            delay = recovery.api_retry_base_delay_seconds * (3**attempt)
            logger.warning(
                f"MILESTONE {milestone_number} Phase {phase} transient API error "
                f"(rc={rc}). Retrying in {delay}s "
                f"(attempt {attempt + 1}/{recovery.api_retry_max})..."
            )
            attempt += 1
            await asyncio.sleep(delay)

        elif failure is _CliFailureClass.USAGE_LIMIT:
            reset_seconds = _parse_usage_reset_seconds(stdout, stderr)
            cap_seconds = recovery.usage_limit_wait_cap_minutes * 60
            if (
                reset_seconds is not None
                and reset_seconds <= cap_seconds
                and usage_wait_cycles < _USAGE_WAIT_MAX_CYCLES
            ):
                wait_seconds = reset_seconds + _USAGE_WAIT_BUFFER_SECONDS
                usage_wait_cycles += 1
                logger.warning(
                    f"MILESTONE {milestone_number} Phase {phase} usage limit detected. "
                    f"Waiting {wait_seconds}s "
                    f"(cycle {usage_wait_cycles}/{_USAGE_WAIT_MAX_CYCLES})..."
                )
                await asyncio.sleep(wait_seconds)
            else:
                reset_display = "unknown" if reset_seconds is None else f"{reset_seconds}s"
                logger.error(
                    f"===== FOREMAN PAUSED (usage limit) \N{EM DASH} milestone "
                    f"{milestone_number} Phase {phase} ===== reset={reset_display} "
                    f"cap={cap_seconds}s. Cursor NOT advanced; re-run the Foreman to "
                    f"resume from milestone {milestone_number}. ======"
                )
                return rc, stdout, stderr, True

        else:
            return rc, stdout, stderr, False


def _extract_operator_review(stdout: str) -> str | None:
    """Return the summary on the last operator-review sentinel line, or None."""
    summary = None
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith(_OPERATOR_REVIEW_SENTINEL):
            summary = stripped[len(_OPERATOR_REVIEW_SENTINEL) :].strip()
    if summary is None:
        return None
    # A bare sentinel still has to pause the build, so it cannot read as empty.
    return summary[:_OPERATOR_REVIEW_MAX_CHARS] or "(no summary given)"


async def _run_phase(
    milestone_number: int,
    phase: int,
    prompt: str,
    *,
    project_path: Path,
    model: str | None,
    timeout: int | None,
    recovery: config_loader.RecoveryConfig,
    effort: str | None,
    logger: logging.Logger,
    detail: dict,
) -> Tuple[MilestoneStatus | None, str, float]:
    """Run one phase's CLI call. Return (failure status, stdout, seconds taken).

    A status other than None ends the milestone, and `detail` then says why.
    """
    label = f"MILESTONE {milestone_number} Phase {phase}"
    start_time = time.monotonic()
    try:
        rc, stdout, stderr, paused = await _invoke_with_recovery(
            prompt=prompt,
            project_path=project_path,
            milestone_number=milestone_number,
            phase=phase,
            model=model,
            timeout=timeout,
            recovery=recovery,
            effort=effort,
        )
    except asyncio.TimeoutError:
        # No result line: there is no exit code, and the streams are unavailable.
        duration = time.monotonic() - start_time
        detail.update(phase=phase, returncode=None, timed_out=True)
        logger.error(f"{label} TIMEOUT after {duration:.1f}s (limit={timeout}s)")
        return MilestoneStatus.TIMEOUT, "", duration

    duration = time.monotonic() - start_time
    logger.info(
        f"{label} exit_code={rc} duration={duration:.1f}s "
        f"stdout_tail={_tail(stdout, _PHASE_LOG_TAIL_CHARS)!r} "
        f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
    )

    if paused:
        detail.update(phase=phase, returncode=rc, reason="usage_limit_pause")
        return MilestoneStatus.PAUSED_USAGE_LIMIT, stdout, duration
    if rc != 0:
        detail.update(phase=phase, returncode=rc)
        logger.error(
            f"{label} FAILED with exit code {rc}. "
            f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
        )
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
    """Implement, finalize, commit and verify one milestone.

    A status other than COMPLETE comes with its discriminators in `detail`. No
    state is written here: the cursor and the amend belong to the caller.
    """
    recovery = config_loader.get_recovery_config()

    resolved_model = resolve_phase1_model(
        milestone_number, phase1_model, phase1_model_map, model
    )
    resolved_effort = resolve_phase1_effort(phase1_effort, effort)
    logger.info(
        f"MILESTONE {milestone_number} Phase 1 model={resolved_model} "
        f"effort={resolved_effort or 'default'}"
    )
    status, phase1_stdout, phase1_duration = await _run_phase(
        milestone_number,
        1,
        _build_phase1_prompt(milestone_number, milestone_path),
        project_path=project_path,
        model=resolved_model,
        timeout=timeout,
        recovery=recovery,
        effort=resolved_effort,
        logger=logger,
        detail=detail,
    )
    if status is not None:
        return status

    # So that Phase 2's `git diff` shows the files Phase 1 created.
    try:
        await _run_git_intent_to_add(project_path, logger)
    except Exception as exc:
        logger.warning(
            f"MILESTONE {milestone_number} intent-to-add raised {exc!r} "
            "\N{EM DASH} continuing"
        )

    status, phase2_stdout, _ = await _run_phase(
        milestone_number,
        2,
        _build_phase2_prompt(
            milestone_number, milestone_path, phase1_stdout, phase1_duration
        ),
        project_path=project_path,
        model=model,
        timeout=timeout,
        recovery=recovery,
        effort=effort,
        logger=logger,
        detail=detail,
    )
    if status is not None:
        return status

    # Read before the commit, so a failed commit still reports the request.
    review_summary = _extract_operator_review(phase2_stdout)
    if review_summary is not None:
        detail["operator_review"] = review_summary
        logger.warning(
            f"MILESTONE {milestone_number} Phase 2 requested operator review: "
            f"{review_summary}"
        )

    rc, subject = await _run_git_commit(
        project_path, milestone_number, milestone_path, logger
    )
    if rc != 0:
        detail.update(
            reason="commit_failed", phase=2, returncode=rc, expected_subject=subject
        )
        logger.error(
            f"MILESTONE {milestone_number} commit FAILED with exit code {rc} "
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
            phase=2,
            returncode=-1,
            reason="missing_canonical_commit",
            written_subject=subject,
            expected_prefix=expected_prefix,
            head_subject=head_subject,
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
    return (text or "")[-limit:]


async def _run_git(project_path: Path, *args: str) -> Tuple[int, str, str]:
    """Run one git command and return (exit code, stdout, stderr).

    On a timeout or a cancellation the process group is killed and reaped, then the
    exception is re-raised. A spawn `OSError` propagates.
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
        # The whole group: a grandchild holding the pipes outlives a killed child.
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


def _log_git_timeout(what: str, project_path: Path, logger: logging.Logger) -> None:
    logger.error(
        f"{what} timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in "
        f"{project_path} \N{EM DASH} killed."
    )


def _milestone_title(milestone_path: Path) -> str | None:
    """Return the title in the milestone's heading, or None when there is none."""
    try:
        content = milestone_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    match = _COMMIT_TITLE_HEADING_RE.search(content)
    if match is None:
        return None
    title = " ".join(match.group(1).replace("`", "").split())
    return title[:_COMMIT_TITLE_MAX_CHARS].strip() or None


async def _run_git_commit(
    project_path: Path,
    milestone_number: int,
    milestone_path: Path,
    logger: logging.Logger,
) -> Tuple[int, str]:
    """Stage everything and write the milestone commit. Return (exit code, subject)."""
    subject = f"feat: MILESTONE_{milestone_number}"
    title = _milestone_title(milestone_path)
    if title is not None:
        subject = f"{subject} - {title}"

    what = "git add"
    try:
        rc, stdout, stderr = await _run_git(project_path, "add", ".")
        if rc != 0:
            logger.error(
                f"git add exited {rc} in {project_path} \N{EM DASH} no commit written. "
                f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
            )
            return rc, subject

        what = "git commit"
        rc, stdout, stderr = await _run_git(project_path, "commit", "-m", subject)
    except asyncio.TimeoutError:
        _log_git_timeout(what, project_path, logger)
        return _GIT_TIMEOUT_RETURNCODE, subject

    if rc != 0:
        logger.error(
            f"git commit exited {rc} in {project_path}. "
            f"stdout_tail={_tail(stdout, _PHASE_LOG_TAIL_CHARS)!r} "
            f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
        )
    return rc, subject


async def _run_git_amend(
    project_path: Path,
    logger: logging.Logger,
) -> int:
    """Stage everything and fold it into HEAD. Return git's exit code."""
    what = "git add"
    try:
        rc, _, stderr = await _run_git(project_path, "add", ".")
        if rc != 0:
            logger.error(
                f"git add exited {rc} in {project_path} \N{EM DASH} skipping the amend. "
                f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
            )
            return rc

        what = "git commit --amend"
        rc, _, stderr = await _run_git(project_path, "commit", "--amend", "--no-edit")
    except asyncio.TimeoutError:
        _log_git_timeout(what, project_path, logger)
        return _GIT_TIMEOUT_RETURNCODE

    if rc != 0:
        logger.error(
            f"git commit --amend exited {rc} in {project_path}. "
            f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
        )
    return rc


async def _run_git_intent_to_add(project_path: Path, logger: logging.Logger) -> int:
    """Make untracked files show in `git diff`. Return git's exit code."""
    try:
        rc, _, stderr = await _run_git(project_path, "add", "--intent-to-add", ".")
    except asyncio.TimeoutError:
        _log_git_timeout("git add --intent-to-add", project_path, logger)
        return _GIT_TIMEOUT_RETURNCODE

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
    """Check that HEAD is this milestone's commit.

    Returns (matched, HEAD subject), or (False, error) when git log fails.
    """
    try:
        rc, stdout, stderr = await _run_git(
            project_path, "log", "-1", "--pretty=format:%s"
        )
    # Must stay first: `TimeoutError` is a subclass of `OSError`.
    except asyncio.TimeoutError:
        return False, (
            f"git log timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s "
            f"in {project_path}"
        )
    except OSError as exc:
        return False, f"git log could not be started: {exc!r}"

    if rc != 0:
        return False, f"git log exited {rc}: {stderr.strip()}"
    head_subject = stdout.strip()
    prefix = f"feat: MILESTONE_{milestone_number}"
    matched = head_subject == prefix or head_subject.startswith(prefix + " ")
    return matched, head_subject


def _build_phase1_prompt(milestone_number: int, milestone_path: Path | str) -> str:
    """Return the Phase 1 (Implement) prompt. The spec is named, never inlined."""
    spec_path = Path(milestone_path).absolute()
    return f"""# Directive Content

Implement all technical tasks for Milestone {milestone_number}.

The milestone specification is the file at:
{spec_path}

Read that file first. It is the authoritative bounding box for this
work, and its content is deliberately NOT reproduced here.

# Supplementary Context

This invocation is Phase 1 (Implement) of the Two-Phase Milestone
Execution Protocol described in your coding-agent persona. Follow that
protocol's "Phase 1: The 'Implement' Command" sub-section exactly.

# Output Instructions

Implement Milestone {milestone_number}'s technical tasks, then write
and run tests that verify your work, running them the way your
persona says to run tests. Stop without committing:
the engine writes this milestone's commit itself. The retrospective,
described in your persona's Retrospective Format section, belongs to
Phase 2: do not write it now. Discharge Phase 1's
obligations under the Two-Phase Protocol and then stop; Phase 2 is
dispatched as a separate invocation."""


def _build_phase2_prompt(
    milestone_number: int,
    milestone_path: Path | str,
    phase1_stdout: str,
    phase1_duration: float,
) -> str:
    """Return the Phase 2 (Finalize) prompt, carrying the tail of Phase 1's stdout."""
    spec_path = Path(milestone_path).absolute()
    tail = _tail(phase1_stdout, _PHASE1_CONTEXT_TAIL_CHARS)
    prompt = f"""# Directive Content

Finalize Milestone {milestone_number}.

The milestone specification is the file at:
{spec_path}

# Supplementary Context

This invocation is Phase 2 (Finalize) of the Two-Phase Milestone
Execution Protocol described in your coding-agent persona. Follow that
protocol's Phase 2 sub-section exactly.

Phase 1 was a separate invocation. Its work is uncommitted in the
working tree: inspect it with `git status` and `git diff`. HEAD is the
previous milestone.

Phase 1 completed in {phase1_duration:.1f}s. The trailing output of
Phase 1 was:

```
{tail}
```

# Output Instructions

Add a new entry to the top of `.ai/RETROSPECTIVE.md`, directly below
the `# Retrospective Log` title, using
your persona's Retrospective Format section. Reflect on the Phase 1
output above in the entry's 'Phase 1 Execution Analysis' section. If one
of the persona's operator review triggers holds, end your final message
with the `OPERATOR REVIEW REQUESTED: <one line>` sentinel line.

Then stop: do NOT commit and do not stage anything. The engine writes
this milestone's commit once this invocation returns."""
    if phase1_duration > _PHASE1_PERF_FLAG_THRESHOLD:
        prompt += (
            f"\nNOTE: Phase 1 took {phase1_duration:.1f}s (over the 300s mark). "
            "In 'Phase 1 Execution Analysis', say where the time went. If an earlier "
            "entry of this retrospective already records the same cause, cite that "
            "milestone and say only whether this one differs; do not repeat its "
            "suggestions. A long Phase 1 is expected as the suite grows and is not "
            "by itself a fault."
        )
    return prompt


def _app_root_exists() -> bool:
    return Path("/app").exists()


def _resolve_project_root() -> Path:
    """Return `DELTA_FRAMEWORK_ROOT`, else `/app`, else the working directory."""
    override = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if override:
        return Path(override)
    if _app_root_exists():
        return Path("/app")
    return Path.cwd()


def resolve_phase1_model(
    milestone_number: int,
    phase1_model: str | None,
    phase1_model_map: dict | None,
    model: str | None,
) -> str | None:
    """Pick the Phase 1 model: map[n] > map["default"] > phase1_model > model."""
    if phase1_model_map is not None:
        for key in (milestone_number, "default"):
            if phase1_model_map.get(key) is not None:
                return phase1_model_map[key]
    if phase1_model is not None:
        return phase1_model
    return model


def resolve_phase1_effort(phase1_effort: str | None, effort: str | None) -> str | None:
    """Pick the Phase 1 effort; None means the CLI default."""
    return phase1_effort if phase1_effort is not None else effort


def _state_path(project_path: Path) -> Path:
    return project_path / ".ai" / "foreman_state.json"


def _read_state(project_path: Path) -> dict:
    """Return the Foreman state, or {} when there is none. Invalid JSON raises."""
    try:
        text = _state_path(project_path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    state = json.loads(text)
    return state if isinstance(state, dict) else {}


def _write_state(project_path: Path, state: dict) -> None:
    """Replace the state file atomically."""
    state_path = _state_path(project_path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_name(state_path.name + ".tmp")
    tmp_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, state_path)


def _is_milestone_number(value: object) -> bool:
    # bool subclasses int, so True would pass as milestone 1.
    return isinstance(value, int) and not isinstance(value, bool)


def _read_cursor(project_path: Path) -> int | None:
    value = _read_state(project_path).get("last_processed_milestone")
    return value if _is_milestone_number(value) else None


def _read_operator_review(project_path: Path) -> dict | None:
    entry = _read_state(project_path).get("operator_review")
    if isinstance(entry, dict) and _is_milestone_number(entry.get("milestone")):
        return entry
    return None


def discover_milestones(
    milestones_dir: Path, project_path: Path | None = None
) -> List[Tuple[int, Path]]:
    """List `MILESTONE_<n>.md` files in ascending order of `n`.

    With `project_path`, milestones at or below its recorded cursor are left out.
    """
    milestones: List[Tuple[int, Path]] = []
    for path in milestones_dir.iterdir():
        match = _MILESTONE_FILE_RE.fullmatch(path.name)
        if match:
            milestones.append((int(match.group(1)), path))
    milestones.sort()

    if project_path is not None:
        cursor = _read_cursor(project_path)
        if cursor is not None:
            milestones = [item for item in milestones if item[0] > cursor]
    return milestones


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
    """Run every unprocessed milestone of a project, in ascending order.

    Returns 0 when all are done, 1 when a milestone fails, and 2 on a resumable
    pause (usage limit or operator review).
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
                f"thread {thread_uuid} not found in {db_path} \N{EM DASH} "
                "seeding a new row (no Plan CLI seed for this UUID)"
            )
            thread = await repo.create(uuid=thread_uuid)

        # Acknowledged before discovery, so the empty-list exit clears it too.
        if (
            (entry := _read_operator_review(project_path)) is not None
            and (cursor := _read_cursor(project_path)) is not None
            and entry["milestone"] <= cursor
        ):
            logger.info(
                f"Resuming past operator review requested at milestone {entry['milestone']}"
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

            # `phase`, `returncode` and the like come only from `detail`.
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

            # The cursor is written before the amend, so each commit carries its own.
            state = _read_state(project_path)
            state["last_processed_milestone"] = milestone_number
            _write_state(project_path, state)

            try:
                rc = await _run_git_amend(project_path, logger)
                if rc != 0:
                    logger.warning(
                        f"commit amendment for milestone {milestone_number} exited {rc} "
                        "\N{EM DASH} continuing"
                    )
            except Exception as exc:
                logger.warning(
                    f"commit amendment for milestone {milestone_number} raised {exc!r} "
                    "\N{EM DASH} continuing"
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
                    f"===== FOREMAN PAUSED (operator review) \N{EM DASH} milestone "
                    f"{milestone_number} ===== {detail['operator_review']}. Milestone "
                    f"{milestone_number} is committed and the cursor advanced; read "
                    ".ai/RETROSPECTIVE.md \N{SECTION SIGN} \"Operator Review Requested\" "
                    f"for milestone {milestone_number}, act, and re-run the Foreman to "
                    f"resume from milestone {milestone_number + 1}. ======"
                )
                return 2

        return 0
    finally:
        await repo.close()
