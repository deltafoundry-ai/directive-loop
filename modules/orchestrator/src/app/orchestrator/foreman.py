"""Foreman engine core: milestone discovery, cursor state and the milestone orchestration loop.

Library-only: there is no ``__main__`` entry point here. The loop dispatches each unprocessed
milestone to the ``_run_milestone`` seam and amends its commit through the ``_run_git_amend``
seam; both are module-level names whose bodies later milestones replace in place.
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

_STATE_FILENAME = "foreman_state.json"
_CURSOR_KEY = "last_processed_milestone"
_OPERATOR_REVIEW_KEY = "operator_review"
_MILESTONE_FILE_RE = re.compile(r"^MILESTONE_(\d+)\.md$")


class MilestoneStatus(str, Enum):
    """Outcome of one milestone's execution."""

    COMPLETE = "complete"
    PHASE1_FAILED = "phase1_failed"
    PHASE2_FAILED = "phase2_failed"
    TIMEOUT = "timeout"
    PAUSED_USAGE_LIMIT = "paused_usage_limit"


# --------------------------------------------------------------------------- resolution helpers


def _app_root_exists() -> bool:
    return Path("/app").exists()


def _resolve_project_root() -> Path:
    """Return ``DELTA_FRAMEWORK_ROOT`` (set and non-empty), then ``/app``, then the cwd."""
    env_root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if env_root is not None and env_root != "":
        return Path(env_root)
    if _app_root_exists():
        return Path("/app")
    return Path.cwd()


def resolve_phase1_model(
    milestone_number: int,
    phase1_model: str | None,
    phase1_model_map: dict | None,
    model: str | None,
) -> str | None:
    """Resolve Phase 1's model: ``map[n]`` > ``map["default"]`` > ``phase1_model`` > ``model``.

    A tier matches only when its value is not ``None``.
    """
    if phase1_model_map is not None:
        routed = phase1_model_map.get(milestone_number)
        if routed is not None:
            return routed
        default = phase1_model_map.get("default")
        if default is not None:
            return default
    if phase1_model is not None:
        return phase1_model
    return model


def resolve_phase1_effort(phase1_effort: str | None, effort: str | None) -> str | None:
    """Resolve Phase 1's effort: ``phase1_effort`` when set, else ``effort``."""
    return phase1_effort if phase1_effort is not None else effort


# --------------------------------------------------------------------------- state file


def _state_file(project_path: Path) -> Path:
    return Path(project_path) / ".ai" / _STATE_FILENAME


def _write_state(project_path: Path, state: dict) -> None:
    """Write ``foreman_state.json`` atomically: a temp file in ``.ai/``, then ``os.replace``."""
    state_dir = Path(project_path) / ".ai"
    state_dir.mkdir(parents=True, exist_ok=True)
    target = state_dir / _STATE_FILENAME
    tmp = state_dir / f"{_STATE_FILENAME}.tmp"
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)


def _read_state(project_path: Path) -> dict:
    """Read ``foreman_state.json``; ``{}`` when absent or not an object. Invalid JSON raises."""
    path = _state_file(project_path)
    if not path.exists():
        return {}
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        return {}
    return state


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _read_cursor(project_path: Path) -> int | None:
    """Return ``last_processed_milestone`` when it is an ``int`` (never a ``bool``), else ``None``."""
    state = _read_state(project_path)
    val = state.get(_CURSOR_KEY)
    if _is_strict_int(val):
        return val
    return None


def _read_operator_review(project_path: Path) -> dict | None:
    """Return the ``operator_review`` entry when it is a dict with an ``int`` milestone."""
    state = _read_state(project_path)
    entry = state.get(_OPERATOR_REVIEW_KEY)
    if isinstance(entry, dict) and _is_strict_int(entry.get("milestone")):
        return entry
    return None


# --------------------------------------------------------------------------- discovery


def discover_milestones(
    milestones_dir: Path, project_path: Path | None = None
) -> List[Tuple[int, Path]]:
    """Return ``(number, path)`` for every ``MILESTONE_<n>.md``, ascending by number.

    When ``project_path`` is given, milestones at or below its recorded cursor are dropped.
    """
    milestones: List[Tuple[int, Path]] = []
    for entry in Path(milestones_dir).iterdir():
        match = _MILESTONE_FILE_RE.match(entry.name)
        if match is None:
            continue
        milestones.append((int(match.group(1)), entry))
    milestones.sort(key=lambda item: item[0])

    if project_path is not None:
        cursor = _read_cursor(project_path)
        if cursor is not None:
            milestones = [(n, p) for n, p in milestones if n > cursor]
    return milestones


# --------------------------------------------------------------------------- build recovery


class _CliFailureClass(str, Enum):
    """How a non-zero Claude CLI exit is handled by ``_invoke_with_recovery``."""

    TRANSIENT_API = "transient_api"
    USAGE_LIMIT = "usage_limit"
    FATAL = "fatal"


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

_USAGE_RESET_PATTERNS = (
    re.compile(r"retry[- ]after[:\s]+(\d+)\s*(s|sec|secs|seconds)?\b", re.IGNORECASE),
    re.compile(
        rf"(?:try again|resets?|available|reset)\s+in\s+(\d+)\s*({_UNIT_ALTERNATION})\b",
        re.IGNORECASE,
    ),
)


def classify_cli_failure(returncode: int, stdout: str, stderr: str) -> _CliFailureClass:
    """Classify a CLI exit: usage limit before transient API error; anything else is FATAL."""
    if returncode == 0:
        return _CliFailureClass.FATAL
    haystack = f"{stderr}\n{stdout[-_CLI_CLASSIFY_STDOUT_TAIL_CHARS:]}".lower()
    if any(sig in haystack for sig in _CLI_USAGE_LIMIT_SIGNATURES):
        return _CliFailureClass.USAGE_LIMIT
    if any(sig in haystack for sig in _CLI_TRANSIENT_API_SIGNATURES):
        return _CliFailureClass.TRANSIENT_API
    return _CliFailureClass.FATAL


def _parse_usage_reset_seconds(stdout: str, stderr: str = "") -> int | None:
    """Return the trigger-anchored reset window in seconds, or ``None`` when none is stated.

    Absolute clock times (``resets 2pm (America/Merida)``) return ``None`` by scope: ``None``
    routes to a safe resumable pause.
    """
    haystack = f"{stderr}\n{stdout[-_CLI_CLASSIFY_STDOUT_TAIL_CHARS:]}"
    for pattern in _USAGE_RESET_PATTERNS:
        match = pattern.search(haystack)
        if match is None:
            continue
        amount = int(match.group(1))
        unit = (match.group(2) or "").lower()
        multiplier = 1 if not unit else _UNIT_SECONDS[unit]
        return amount * multiplier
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
    """Invoke the Claude CLI, retrying transient API errors and waiting out short usage limits.

    Returns ``(returncode, stdout, stderr, paused)``; ``paused`` is ``True`` only when a usage
    limit could not be waited out. ``asyncio.TimeoutError`` and ``FileNotFoundError`` propagate.
    """
    persona_file = str(Path(project_path) / _CODING_PERSONA_RELPATH)
    attempt = 0
    usage_wait_cycles = 0

    while True:
        returncode, stdout, stderr = await tools.invoke_claude_cli(
            prompt=prompt,
            project_path=str(project_path),
            model=model,
            timeout=timeout,
            effort=effort,
            persona_file=persona_file,
        )
        if returncode == 0:
            return 0, stdout, stderr, False

        cls = classify_cli_failure(returncode, stdout, stderr)

        if cls == _CliFailureClass.TRANSIENT_API:
            if attempt < recovery.api_retry_max:
                delay = recovery.api_retry_base_delay_seconds * (3**attempt)
                logger.warning(
                    f"MILESTONE {milestone_number} Phase {phase} transient API error "
                    f"(rc={returncode}). Retrying in {delay}s "
                    f"(attempt {attempt + 1}/{recovery.api_retry_max})..."
                )
                attempt += 1
                await asyncio.sleep(delay)
                continue
            return returncode, stdout, stderr, False

        if cls == _CliFailureClass.USAGE_LIMIT:
            reset_seconds = _parse_usage_reset_seconds(stdout, stderr)
            cap_seconds = recovery.usage_limit_wait_cap_minutes * 60
            if (
                reset_seconds is not None
                and reset_seconds <= cap_seconds
                and usage_wait_cycles < _USAGE_WAIT_MAX_CYCLES
            ):
                wait_seconds = reset_seconds + _USAGE_WAIT_BUFFER_SECONDS
                k = usage_wait_cycles + 1
                logger.warning(
                    f"MILESTONE {milestone_number} Phase {phase} usage limit detected. "
                    f"Waiting {wait_seconds}s (cycle {k}/{_USAGE_WAIT_MAX_CYCLES})..."
                )
                usage_wait_cycles += 1
                await asyncio.sleep(wait_seconds)
                continue
            reset_display = "unknown" if reset_seconds is None else f"{reset_seconds}s"
            logger.error(
                f"===== FOREMAN PAUSED (usage limit) — milestone {milestone_number} "
                f"Phase {phase} ===== reset={reset_display} cap={cap_seconds}s. Cursor NOT "
                f"advanced; re-run the Foreman to resume from milestone {milestone_number}. ======"
            )
            return returncode, stdout, stderr, True

        return returncode, stdout, stderr, False


# --------------------------------------------------------------------------- engine git helpers

_GIT_SUBPROCESS_TIMEOUT_SECONDS = 10
_GIT_REAP_TIMEOUT_SECONDS = 2
_GIT_TIMEOUT_RETURNCODE = 124
_COMMIT_TITLE_MAX_CHARS = 60
_PHASE_LOG_TAIL_CHARS = 500
_COMMIT_TITLE_HEADING_RE = re.compile(
    r"^#{2,4}[ \t]+Milestone[ \t]+\d+[ \t]*[:\-—][ \t]*([^\n]+)$", re.MULTILINE
)
_WHITESPACE_RUN_RE = re.compile(r"\s+")


def _tail(text: str | None, limit: int) -> str:
    """Return the last ``limit`` characters of ``text`` (``""`` for ``None``)."""
    return (text or "")[-limit:]


def _milestone_title(milestone_path: Path) -> str | None:
    """Return the sanitized title of the spec's milestone heading, or ``None`` rather than guess."""
    try:
        content = milestone_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    match = _COMMIT_TITLE_HEADING_RE.search(content)
    if match is None or not match.group(1).strip():
        return None
    title = match.group(1).replace("`", "")
    title = _WHITESPACE_RUN_RE.sub(" ", title)
    title = title[:_COMMIT_TITLE_MAX_CHARS].strip()
    return title or None


async def _git_communicate_or_kill_group(
    process: asyncio.subprocess.Process,
) -> Tuple[bytes, bytes]:
    """Read a git process's output under the git bound; on timeout or cancellation kill its
    process group, reap it (bounded) and re-raise."""
    try:
        return await asyncio.wait_for(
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


async def _run_git(project_path: Path, argv: Tuple[str, ...]) -> Tuple[int, str, str]:
    """Run one git command (never a shell) in ``project_path``; return (rc, stdout, stderr).

    Raises ``asyncio.TimeoutError`` after killing a hung process group; a spawn ``OSError``
    and ``asyncio.CancelledError`` propagate.
    """
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(project_path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    stdout, stderr = await _git_communicate_or_kill_group(process)
    return (
        process.returncode,
        (stdout or b"").decode("utf-8", errors="replace"),
        (stderr or b"").decode("utf-8", errors="replace"),
    )


async def _run_git_commit(
    project_path: Path,
    milestone_number: int,
    milestone_path: Path,
    logger: logging.Logger,
) -> Tuple[int, str]:
    """Write the milestone commit: ``git add .`` then ``git commit -m <subject>``.

    The engine is the sole constructor of the subject. Returns ``(rc, subject)``; ``124`` on a hang.
    """
    title = _milestone_title(milestone_path)
    if title:
        subject = f"feat: MILESTONE_{milestone_number} - {title}"
    else:
        subject = f"feat: MILESTONE_{milestone_number}"

    try:
        rc, _stdout, stderr = await _run_git(project_path, ("git", "add", "."))
    except asyncio.TimeoutError:
        logger.error(
            f"git add timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in {project_path} — killed."
        )
        return _GIT_TIMEOUT_RETURNCODE, subject
    if rc != 0:
        tail = _tail(stderr, _PHASE_LOG_TAIL_CHARS)
        logger.error(
            f"git add exited {rc} in {project_path} — no commit written. stderr_tail={tail!r}"
        )
        return rc, subject

    try:
        rc, stdout, stderr = await _run_git(project_path, ("git", "commit", "-m", subject))
    except asyncio.TimeoutError:
        logger.error(
            f"git commit timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in {project_path} — killed."
        )
        return _GIT_TIMEOUT_RETURNCODE, subject
    if rc != 0:
        stdout_tail = _tail(stdout, _PHASE_LOG_TAIL_CHARS)
        stderr_tail = _tail(stderr, _PHASE_LOG_TAIL_CHARS)
        logger.error(
            f"git commit exited {rc} in {project_path}. "
            f"stdout_tail={stdout_tail!r} stderr_tail={stderr_tail!r}"
        )
        return rc, subject
    return 0, subject


async def _run_git_intent_to_add(project_path: Path, logger: logging.Logger) -> int:
    """Record untracked paths in the index without their content (``git add --intent-to-add .``)."""
    try:
        rc, _stdout, stderr = await _run_git(
            project_path, ("git", "add", "--intent-to-add", ".")
        )
    except asyncio.TimeoutError:
        logger.error(
            f"git add --intent-to-add timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in "
            f"{project_path} — killed."
        )
        return _GIT_TIMEOUT_RETURNCODE
    if rc != 0:
        tail = _tail(stderr, _PHASE_LOG_TAIL_CHARS)
        logger.warning(
            f"git add --intent-to-add exited {rc} in {project_path} — Phase 2 runs without it. "
            f"stderr_tail={tail!r}"
        )
        return rc
    return 0


async def _verify_canonical_commit(project_path: Path, milestone_number: int) -> Tuple[bool, str]:
    """Check HEAD's subject is ``feat: MILESTONE_<N>`` exactly or followed by a space.

    Returns ``(matched, head_subject)``, or ``(False, <error text>)`` when git fails.
    """
    try:
        returncode, stdout, stderr = await _run_git(
            project_path, ("git", "log", "-1", "--pretty=format:%s")
        )
    except asyncio.TimeoutError:
        # Caught before OSError: TimeoutError is an OSError subclass.
        return False, (
            f"git log timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in {project_path}"
        )
    except OSError as exc:
        return False, f"git log could not be started: {exc!r}"
    if returncode != 0:
        detail_text = stderr.strip()
        return False, f"git log exited {returncode}: {detail_text}"

    head_subject = stdout.strip()
    prefix = f"feat: MILESTONE_{milestone_number}"
    matched = head_subject == prefix or head_subject.startswith(prefix + " ")
    return matched, head_subject


# --------------------------------------------------------------------------- phase prompts

_PHASE1_CONTEXT_TAIL_CHARS: int = 4000
_PHASE1_PERF_FLAG_THRESHOLD: float = 300.0


def _build_phase1_prompt(milestone_number: int, milestone_path: Path | str) -> str:
    """Build the Phase 1 (Implement) prompt: three canonical ``# H1`` sections, spec by pointer."""
    spec_path = Path(milestone_path).absolute()
    return (
        "# Directive Content\n"
        "\n"
        f"Implement all technical tasks for Milestone {milestone_number}.\n"
        "\n"
        "The milestone specification is the file at:\n"
        f"{spec_path}\n"
        "\n"
        "Read that file FIRST. It is the authoritative bounding box for this\n"
        "work, and its content is deliberately NOT reproduced here.\n"
        "\n"
        "# Supplementary Context\n"
        "\n"
        "This invocation is Phase 1 (Implement) of the Two-Phase Milestone Execution "
        "Protocol described in your coding-agent persona. Follow that protocol's "
        "\"Phase 1: The 'Implement' Command\" sub-section exactly.\n"
        "\n"
        "# Output Instructions\n"
        "\n"
        f"Implement Milestone {milestone_number}'s technical tasks, then write and run tests "
        "that verify your work, running them the way your coding-agent persona says to run "
        "tests. Stop without committing: the engine writes this milestone's commit itself. "
        "Discharge Phase 1's obligations under the Two-Phase Protocol and then stop; Phase 2 "
        "is dispatched as a separate invocation.\n"
    )


def _build_phase2_prompt(
    milestone_number: int,
    milestone_path: Path | str,
    phase1_stdout: str,
    phase1_duration: float,
) -> str:
    """Build the Phase 2 (Finalize) prompt with the bounded, fenced Phase 1 stdout tail."""
    spec_path = Path(milestone_path).absolute()
    tail = _tail(phase1_stdout, _PHASE1_CONTEXT_TAIL_CHARS)
    prompt = (
        "# Directive Content\n"
        "\n"
        f"Finalize Milestone {milestone_number}.\n"
        "\n"
        "The milestone specification is the file at:\n"
        f"{spec_path}\n"
        "\n"
        "# Supplementary Context\n"
        "\n"
        "This invocation is Phase 2 (Finalize) of the Two-Phase Milestone Execution "
        "Protocol described in your coding-agent persona.\n"
        "\n"
        "Phase 1 (Implement) ran as a separate invocation; you hold none of its context. "
        "Its work is uncommitted in the working tree: inspect it with `git status` and "
        "`git diff`. HEAD is the previous milestone.\n"
        "\n"
        f"Phase 1 completed in {phase1_duration:.1f}s. The tail of its output follows:\n"
        "\n"
        "```\n"
        f"{tail}\n"
        "```\n"
        "\n"
        "# Output Instructions\n"
        "\n"
        "Add a new entry to the top of `.ai/RETROSPECTIVE.md`, directly below the "
        "`# Retrospective Log` title, following your persona's Retrospective Format section. "
        "Reflect on the Phase 1 output above in the entry's `Phase 1 Execution Analysis` "
        "section.\n"
        "\n"
        "If one of your persona's operator review triggers holds, make the last line of your "
        "final message exactly `OPERATOR REVIEW REQUESTED: <one line>`.\n"
        "\n"
        "Then stop: do NOT commit, and do not stage anything. The engine writes the commit "
        "once this invocation returns.\n"
    )
    if phase1_duration > _PHASE1_PERF_FLAG_THRESHOLD:
        prompt += (
            f"\nNOTE: Phase 1 took {phase1_duration:.1f}s (over the 300s mark). "
            "In 'Phase 1 Execution Analysis', say where the time went. If an earlier entry of "
            "this retrospective already records the same cause, cite that milestone and say "
            "only whether this one differs; do not repeat its suggestions. A long Phase 1 is "
            "expected as the suite grows and is not by itself a fault.\n"
        )
    return prompt


# --------------------------------------------------------------------------- execution seams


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
    """Run one milestone: Phase 1, intent-to-add, Phase 2, review extraction, commit and gate.

    Logs through the ``logger`` it is given and fills ``detail`` with the failure discriminator
    the loop's ``MILESTONE_END`` carries. ``thread_id`` and ``container_name`` are part of the
    pinned seam and are not consumed here.
    """
    n = milestone_number

    # Step 12: Phase 1 (Implement).
    resolved_model = resolve_phase1_model(milestone_number, phase1_model, phase1_model_map, model)
    resolved_effort = resolve_phase1_effort(phase1_effort, effort)
    logger.info(f"MILESTONE {n} Phase 1 model={resolved_model} effort={resolved_effort or 'default'}")
    prompt = _build_phase1_prompt(milestone_number, milestone_path)
    recovery = config_loader.get_recovery_config()

    started = time.monotonic()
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
        d = time.monotonic() - started
        logger.error(f"MILESTONE {n} Phase 1 TIMEOUT after {d:.1f}s (limit={timeout}s)")
        detail["phase"] = 1
        detail["returncode"] = None
        detail["timed_out"] = True
        return MilestoneStatus.TIMEOUT
    phase1_duration = time.monotonic() - started
    logger.info(
        f"MILESTONE {n} Phase 1 exit_code={rc} duration={phase1_duration:.1f}s "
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
            f"MILESTONE {n} Phase 1 FAILED with exit code {rc}. "
            f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
        )
        detail["phase"] = 1
        detail["returncode"] = rc
        return MilestoneStatus.PHASE1_FAILED
    phase1_stdout = stdout

    # Step 13b: index Phase 1's new files so Phase 2's `git diff` shows them.
    try:
        await _run_git_intent_to_add(project_path, logger)
    except Exception as exc:
        logger.warning(f"MILESTONE {n} intent-to-add raised {exc!r} — continuing")

    # Step 14: Phase 2 (Finalize).
    prompt = _build_phase2_prompt(milestone_number, milestone_path, phase1_stdout, phase1_duration)
    started = time.monotonic()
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
        d = time.monotonic() - started
        logger.error(f"MILESTONE {n} Phase 2 TIMEOUT after {d:.1f}s (limit={timeout}s)")
        detail["phase"] = 2
        detail["returncode"] = None
        detail["timed_out"] = True
        return MilestoneStatus.TIMEOUT
    d = time.monotonic() - started
    logger.info(
        f"MILESTONE {n} Phase 2 exit_code={rc} duration={d:.1f}s "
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
            f"MILESTONE {n} Phase 2 FAILED with exit code {rc}. "
            f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
        )
        detail["phase"] = 2
        detail["returncode"] = rc
        return MilestoneStatus.PHASE2_FAILED

    # Step 14c: operator-review sentinel (the pause itself is the loop's).
    review_summary = _extract_operator_review(stdout)
    if review_summary is not None:
        detail["operator_review"] = review_summary
        logger.warning(f"MILESTONE {n} Phase 2 requested operator review: {review_summary}")

    # Step 14b: the engine writes the milestone commit.
    rc, subject = await _run_git_commit(project_path, milestone_number, milestone_path, logger)
    if rc != 0:
        detail["reason"] = "commit_failed"
        detail["phase"] = 2
        detail["returncode"] = rc
        detail["expected_subject"] = subject
        logger.error(
            f"MILESTONE {n} commit FAILED with exit code {rc} (subject {subject!r}). "
            "Cursor not advanced."
        )
        return MilestoneStatus.PHASE2_FAILED
    logger.info(f"MILESTONE {n} committed: {subject}")

    # Step 15a: canonical-commit verification gate.
    commit_ok, head_subject = await _verify_canonical_commit(project_path, milestone_number)
    if not commit_ok:
        detail.update(
            {
                "phase": 2,
                "returncode": -1,
                "reason": "missing_canonical_commit",
                "written_subject": subject,
                "expected_prefix": f"feat: MILESTONE_{milestone_number}",
                "head_subject": head_subject,
            }
        )
        logger.error(
            "PHASE 2 COMPLETION CHECK: FAILED\n"
            f"  expected HEAD subject prefix: feat: MILESTONE_{n}\n"
            f"  actual HEAD subject: {head_subject}\n"
            "Cursor not advanced."
        )
        return MilestoneStatus.PHASE2_FAILED
    logger.info(f"PHASE 2 COMPLETION CHECK: PASSED (HEAD: {head_subject})")

    # Step 15b: Phase 3 is retired.
    return MilestoneStatus.COMPLETE


def _extract_operator_review(stdout: str) -> str | None:
    """Return the summary of the last ``OPERATOR REVIEW REQUESTED:`` line, or ``None``.

    The summary is stripped and capped at 300 characters; an empty one becomes
    ``"(no summary given)"``.
    """
    sentinel = "OPERATOR REVIEW REQUESTED:"
    found: str | None = None
    for line in (stdout or "").splitlines():
        stripped = line.strip()
        if stripped.startswith(sentinel):
            found = stripped[len(sentinel):].strip()
    if found is None:
        return None
    if not found:
        return "(no summary given)"
    return found[:300]


async def _run_git_amend(
    project_path: Path,
    logger: logging.Logger,
) -> int:
    """Run ``git add .`` then ``git commit --amend --no-edit``; return git's exit code (124 on a hang)."""
    try:
        rc, _stdout, stderr = await _run_git(project_path, ("git", "add", "."))
    except asyncio.TimeoutError:
        logger.error(
            f"git add timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in {project_path} — killed."
        )
        return _GIT_TIMEOUT_RETURNCODE
    if rc != 0:
        tail = _tail(stderr, _PHASE_LOG_TAIL_CHARS)
        logger.error(
            f"git add exited {rc} in {project_path} — skipping the amend. stderr_tail={tail!r}"
        )
        return rc

    try:
        rc, _stdout, stderr = await _run_git(
            project_path, ("git", "commit", "--amend", "--no-edit")
        )
    except asyncio.TimeoutError:
        logger.error(
            f"git commit --amend timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in "
            f"{project_path} — killed."
        )
        return _GIT_TIMEOUT_RETURNCODE
    if rc != 0:
        tail = _tail(stderr, _PHASE_LOG_TAIL_CHARS)
        logger.error(f"git commit --amend exited {rc} in {project_path}. stderr_tail={tail!r}")
        return rc
    return 0


# --------------------------------------------------------------------------- orchestration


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
    """Run every unprocessed milestone of ``data/<project_name>`` in ascending order.

    Returns ``0`` when every milestone completed (or none remained), ``1`` on a milestone
    failure, and ``2`` on a pause (usage limit, or an operator review requested).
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

    repo = persistence.ThreadRepository(
        db_path=str((project_root / "data" / "threads.db").absolute())
    )
    try:
        thread = await repo.read(thread_uuid)
        if thread is None:
            logger.warning(
                f"thread {thread_uuid} not found in {db_path} — seeding a new row "
                f"(no Plan CLI seed for this UUID)"
            )
            thread = await repo.create(uuid=thread_uuid)

        if (entry := _read_operator_review(project_path)) is not None and (
            cursor := _read_cursor(project_path)
        ) is not None and entry["milestone"] <= cursor:
            logger.info(f"Resuming past operator review requested at milestone {entry['milestone']}")
            state = _read_state(project_path)
            state.pop(_OPERATOR_REVIEW_KEY, None)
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
            elapsed = round(time.monotonic() - started_at, 2)

            await observability.log_event(
                project_path=str(project_path),
                thread_id=thread_uuid,
                event_type=observability.MILESTONE_END,
                payload={
                    "milestone_index": milestone_number,
                    "milestone_name": milestone_path.stem,
                    "status": status.value,
                    "duration_seconds": elapsed,
                    **detail,
                },
            )

            if status in (
                MilestoneStatus.PHASE1_FAILED,
                MilestoneStatus.PHASE2_FAILED,
                MilestoneStatus.TIMEOUT,
            ):
                thread.status = status.value
                await repo.update(thread)
                return 1

            if status == MilestoneStatus.PAUSED_USAGE_LIMIT:
                thread.status = status.value
                await repo.update(thread)
                return 2

            # COMPLETE: the cursor is written BEFORE the amend, so the commit carries it.
            state = _read_state(project_path)
            state[_CURSOR_KEY] = milestone_number
            _write_state(project_path, state)

            try:
                rc = await _run_git_amend(project_path, logger)
                if rc != 0:
                    logger.warning(
                        f"commit amendment for milestone {milestone_number} exited {rc} — continuing"
                    )
            except Exception as exc:
                logger.warning(
                    f"commit amendment for milestone {milestone_number} raised {exc!r} — continuing"
                )

            thread.status = MilestoneStatus.COMPLETE.value
            await repo.update(thread)

            if detail.get("operator_review") is not None:
                summary = detail["operator_review"]
                state = _read_state(project_path)
                state[_OPERATOR_REVIEW_KEY] = {"milestone": milestone_number, "summary": summary}
                _write_state(project_path, state)
                logger.error(
                    f"===== FOREMAN PAUSED (operator review) — milestone {milestone_number} ===== "
                    f"{summary}. Milestone {milestone_number} is committed and the cursor advanced; "
                    f"read .ai/RETROSPECTIVE.md § \"Operator Review Requested\" for milestone "
                    f"{milestone_number}, act, and re-run the Foreman to resume from milestone "
                    f"{milestone_number + 1}. ======"
                )
                return 2

        return 0
    finally:
        await repo.close()
