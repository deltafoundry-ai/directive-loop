"""Foreman engine core: milestone discovery, state management and the orchestration loop.

Library-only. The live Phase 1 / Phase 2 execution body is the ``_run_milestone`` seam and the
commit amendment is the ``_run_git_amend`` seam; both are declared here and called by the loop.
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
import app.core.tools as tools  # noqa: F401
import app.orchestrator.observability as observability

logger = logging.getLogger(__name__)

_MILESTONE_RE = re.compile(r"^MILESTONE_(\d+)\.md$")
_STATE_FILE = "foreman_state.json"


class MilestoneStatus(str, Enum):
    COMPLETE = "complete"
    PHASE1_FAILED = "phase1_failed"
    PHASE2_FAILED = "phase2_failed"
    TIMEOUT = "timeout"
    PAUSED_USAGE_LIMIT = "paused_usage_limit"


def _app_root_exists() -> bool:
    return Path("/app").exists()


def _resolve_project_root() -> Path:
    """Three tiers: DELTA_FRAMEWORK_ROOT, then /app, then the working directory."""
    framework_root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if framework_root:
        return Path(framework_root)
    if _app_root_exists():
        return Path("/app")
    return Path.cwd()


def _write_state(project_path: Path, state: dict) -> None:
    ai_dir = Path(project_path) / ".ai"
    ai_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = ai_dir / (_STATE_FILE + ".tmp")
    tmp_path.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp_path, ai_dir / _STATE_FILE)


def _read_state(project_path: Path) -> dict:
    state_path = Path(project_path) / ".ai" / _STATE_FILE
    if not state_path.is_file():
        return {}
    data = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {}
    return data


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _read_cursor(project_path: Path) -> int | None:
    value = _read_state(project_path).get("last_processed_milestone")
    if _is_int(value):
        return value
    return None


def _read_operator_review(project_path: Path) -> dict | None:
    entry = _read_state(project_path).get("operator_review")
    if isinstance(entry, dict) and _is_int(entry.get("milestone")):
        return entry
    return None


def discover_milestones(
    milestones_dir: Path, project_path: Path | None = None
) -> List[Tuple[int, Path]]:
    found: List[Tuple[int, Path]] = []
    for path in Path(milestones_dir).iterdir():
        match = _MILESTONE_RE.match(path.name)
        if match:
            found.append((int(match.group(1)), path))
    found.sort(key=lambda item: item[0])
    if project_path is not None:
        cursor = _read_cursor(project_path)
        if cursor is not None:
            found = [item for item in found if item[0] > cursor]
    return found


def resolve_phase1_model(
    milestone_number: int,
    phase1_model: str | None,
    phase1_model_map: dict | None,
    model: str | None,
) -> str | None:
    if phase1_model_map:
        value = phase1_model_map.get(milestone_number)
        if value is not None:
            return value
        value = phase1_model_map.get("default")
        if value is not None:
            return value
    if phase1_model is not None:
        return phase1_model
    return model


def resolve_phase1_effort(phase1_effort: str | None, effort: str | None) -> str | None:
    return phase1_effort if phase1_effort is not None else effort


class _CliFailureClass(str, Enum):
    TRANSIENT_API = "transient_api"
    USAGE_LIMIT = "usage_limit"
    FATAL = "fatal"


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

_CLI_CLASSIFY_STDOUT_TAIL_CHARS: int = 500

_NUMERIC_SIGNATURES = frozenset({"429", "500 ", "502", "503", "504"})
_NUMBER_BEFORE_BAD = re.compile(r"[\w.]\Z")
_NUMBER_AFTER_BAD = re.compile(r"\w|\.\d")
_TEST_COUNT_AFTER = re.compile(r"[ \t]+(?:passed|failed|skipped|deselected)")
_SOURCE_LINE_BEFORE = re.compile(r"(?:\blines? |[\w\-/]+\.[a-z0-9]+:(?:\d+:)?)\Z")


def _build_haystack(stdout: str, stderr: str) -> str:
    return f"{stderr}\n{stdout[-_CLI_CLASSIFY_STDOUT_TAIL_CHARS:]}".lower()


def _numeric_signature_matches(haystack: str, signature: str) -> bool:
    """True when ``signature`` occurs in ``haystack`` as a status code by itself."""
    core = signature.rstrip()
    start = haystack.find(signature)
    while start != -1:
        end = start + len(core)
        before = haystack[:start]
        after = haystack[end:]
        if (
            not _NUMBER_BEFORE_BAD.search(before)
            and not _NUMBER_AFTER_BAD.match(after)
            and not _TEST_COUNT_AFTER.match(after)
            and not _SOURCE_LINE_BEFORE.search(before)
        ):
            return True
        start = haystack.find(signature, start + 1)
    return False


def _matches_any(haystack: str, signatures: tuple[str, ...]) -> bool:
    for signature in signatures:
        if signature in _NUMERIC_SIGNATURES:
            if _numeric_signature_matches(haystack, signature):
                return True
        elif signature in haystack:
            return True
    return False


def classify_cli_failure(returncode: int, stdout: str, stderr: str) -> _CliFailureClass:
    if returncode == 0:
        return _CliFailureClass.FATAL
    haystack = _build_haystack(stdout, stderr)
    if _matches_any(haystack, _CLI_USAGE_LIMIT_SIGNATURES):
        return _CliFailureClass.USAGE_LIMIT
    if _matches_any(haystack, _CLI_TRANSIENT_API_SIGNATURES):
        return _CliFailureClass.TRANSIENT_API
    return _CliFailureClass.FATAL


_UNIT_SECONDS: dict[str, int] = {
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
_UNIT_ALTERNATION: str = "|".join(sorted(_UNIT_SECONDS, key=len, reverse=True))

_USAGE_RESET_PATTERNS: tuple[re.Pattern, ...] = (
    re.compile(r"retry[- ]after[:\s]+(\d+)\s*(s|sec|secs|seconds)?\b", re.IGNORECASE),
    re.compile(
        rf"(?:try again|resets?|available|reset)\s+in\s+(\d+)\s*({_UNIT_ALTERNATION})\b",
        re.IGNORECASE,
    ),
)


def _parse_usage_reset_seconds(stdout: str, stderr: str = "") -> int | None:
    haystack = _build_haystack(stdout, stderr)
    for pattern in _USAGE_RESET_PATTERNS:
        match = pattern.search(haystack)
        if match:
            amount = int(match.group(1))
            unit = match.group(2)
            multiplier = _UNIT_SECONDS[unit.lower()] if unit else 1
            return amount * multiplier
    return None


_USAGE_WAIT_BUFFER_SECONDS: int = 15
_USAGE_WAIT_MAX_CYCLES: int = 2
_CODING_PERSONA_RELPATH: Path = Path("blueprints") / "personas" / "CLAUDE_CODING_AGENT.md"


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
            if attempt < recovery.api_retry_max:
                delay = recovery.api_retry_base_delay_seconds * (3 ** attempt)
                logger.warning(
                    f"MILESTONE {milestone_number} Phase {phase} transient API error "
                    f"(rc={rc}). Retrying in {delay}s "
                    f"(attempt {attempt + 1}/{recovery.api_retry_max})..."
                )
                attempt += 1
                await asyncio.sleep(delay)
                continue
            return (rc, stdout, stderr, False)

        if failure == _CliFailureClass.USAGE_LIMIT:
            reset_seconds = _parse_usage_reset_seconds(stdout, stderr)
            cap_seconds = recovery.usage_limit_wait_cap_minutes * 60
            is_waitable = (
                reset_seconds is not None
                and reset_seconds <= cap_seconds
                and usage_wait_cycles < _USAGE_WAIT_MAX_CYCLES
            )
            if is_waitable:
                wait_seconds = reset_seconds + _USAGE_WAIT_BUFFER_SECONDS
                usage_wait_cycles += 1
                logger.warning(
                    f"MILESTONE {milestone_number} Phase {phase} usage limit detected. "
                    f"Waiting {wait_seconds}s (cycle {usage_wait_cycles}/{_USAGE_WAIT_MAX_CYCLES})..."
                )
                await asyncio.sleep(wait_seconds)
                continue
            reset_display = "unknown" if reset_seconds is None else f"{reset_seconds}s"
            logger.error(
                f"===== FOREMAN PAUSED (usage limit) — milestone {milestone_number} "
                f"Phase {phase} ===== reset={reset_display} cap={cap_seconds}s. "
                f"Cursor NOT advanced; re-run the Foreman to resume from milestone "
                f"{milestone_number}. ======"
            )
            return (rc, stdout, stderr, True)

        return (rc, stdout, stderr, False)


_GIT_SUBPROCESS_TIMEOUT_SECONDS = 10
_GIT_REAP_TIMEOUT_SECONDS = 2
_GIT_TIMEOUT_RETURNCODE = 124
_COMMIT_TITLE_MAX_CHARS = 60
_PHASE_LOG_TAIL_CHARS = 500
_COMMIT_TITLE_HEADING_RE = re.compile(
    r"^#{2,4}[ \t]+Milestone[ \t]+\d+[ \t]*[:\-—][ \t]*([^\n]+)$", re.MULTILINE
)


def _tail(text: str | None, limit: int) -> str:
    return (text or "")[-limit:]


def _milestone_title(milestone_path: Path) -> str | None:
    try:
        content = milestone_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    match = _COMMIT_TITLE_HEADING_RE.search(content)
    if match is None:
        return None
    title = " ".join(match.group(1).replace("`", "").split())
    title = title[:_COMMIT_TITLE_MAX_CHARS].strip()
    return title or None


_PHASE1_CONTEXT_TAIL_CHARS = 4000
_PHASE1_PERF_FLAG_THRESHOLD = 300.0


def _build_phase1_prompt(milestone_number: int, milestone_path: Path) -> str:
    """Assemble the Phase 1 (Implement) prompt: three ``# H1`` sections, spec path named, not inlined."""
    spec_path = Path(milestone_path).absolute()
    return (
        "# Directive Content\n"
        "\n"
        f"Implement all technical tasks for Milestone {milestone_number}.\n"
        "\n"
        "The milestone specification is the file at:\n"
        f"{spec_path}\n"
        "\n"
        "Read that file FIRST. It is the authoritative bounding box for this work, and its "
        "content is deliberately NOT reproduced here.\n"
        "\n"
        "# Supplementary Context\n"
        "\n"
        "This invocation is Phase 1 (Implement) of the Two-Phase Milestone Execution Protocol "
        "described in your coding-agent persona. Follow that protocol's "
        "\"Phase 1: The 'Implement' Command\" sub-section exactly.\n"
        "\n"
        "# Output Instructions\n"
        "\n"
        "Implement the technical tasks the milestone specification describes. Write and run "
        "tests that verify your work, the way your coding-agent persona says to run them.\n"
        "\n"
        "Stop without committing: the engine writes this milestone's commit itself.\n"
        "\n"
        "The retrospective, described in your persona's Retrospective Format section, belongs "
        "to Phase 2; do not write it now.\n"
        "\n"
        "Once your Phase 1 obligations are discharged, stop. Phase 2 is a separate invocation "
        "and will be dispatched on its own."
    )


def _build_phase2_prompt(
    milestone_number: int,
    milestone_path: Path,
    phase1_stdout: str,
    phase1_duration: float,
) -> str:
    """Assemble the Phase 2 (Finalize) prompt; the perf note is appended last when Phase 1 ran long."""
    spec_path = Path(milestone_path).absolute()
    tail = _tail(phase1_stdout, _PHASE1_CONTEXT_TAIL_CHARS)
    prompt = (
        "# Directive Content\n"
        "\n"
        f"Finalize your work for Milestone {milestone_number}.\n"
        "\n"
        "The milestone specification is the file at:\n"
        f"{spec_path}\n"
        "\n"
        "# Supplementary Context\n"
        "\n"
        "This invocation is Phase 2 (Finalize) of the Two-Phase Milestone Execution Protocol "
        "described in your coding-agent persona. Follow that protocol's Phase 2 sub-section "
        "exactly.\n"
        "\n"
        "Phase 1 was a separate invocation; you hold no memory of it. Its work is uncommitted "
        "in the working tree: inspect it with `git status` and `git diff`. HEAD is the previous "
        "milestone.\n"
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
        "`# Retrospective Log` title, using your persona's Retrospective Format section.\n"
        "\n"
        "Reflect on the Phase 1 output in the entry's `Phase 1 Execution Analysis` section.\n"
        "\n"
        "If an operator review trigger holds, make the last line of your final message "
        "exactly `OPERATOR REVIEW REQUESTED: <one line>`.\n"
        "\n"
        "Then stop: do NOT commit, and do not stage anything. The engine writes the commit "
        "after this invocation returns."
    )
    if phase1_duration > _PHASE1_PERF_FLAG_THRESHOLD:
        prompt += (
            f"\nNOTE: Phase 1 took {phase1_duration:.1f}s (over the 300s mark). In 'Phase 1 "
            "Execution Analysis', say where the time went. If an earlier entry of this "
            "retrospective already records the same cause, cite that milestone and say only "
            "whether this one differs; do not repeat its suggestions. A long Phase 1 is "
            "expected as the suite grows and is not by itself a fault."
        )
    return prompt


async def _kill_and_reap_group(proc) -> None:
    """SIGKILL the child's process group (``start_new_session=True`` makes pid the pgid), then reap."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=_GIT_REAP_TIMEOUT_SECONDS)
    except (asyncio.TimeoutError, Exception):
        pass


async def _spawn_git(project_path: Path, *args: str):
    return await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(project_path),
        start_new_session=True,
    )


async def _run_git(
    project_path: Path, args: Tuple[str, ...], what: str, logger: logging.Logger
) -> Tuple[int, str, str, bool]:
    """Run one git call; return ``(rc, stdout, stderr, timed_out)``.

    A hang kills the process group, reaps within the bound, logs the register line and reports
    ``(_GIT_TIMEOUT_RETURNCODE, "", "", True)``. Cancellation kills and reaps, then re-raises.
    A spawn ``OSError`` propagates.
    """
    proc = await _spawn_git(project_path, *args)
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(), timeout=_GIT_SUBPROCESS_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        await _kill_and_reap_group(proc)
        logger.error(
            f"{what} timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in {project_path} — killed."
        )
        return (_GIT_TIMEOUT_RETURNCODE, "", "", True)
    except asyncio.CancelledError:
        await _kill_and_reap_group(proc)
        raise
    stdout_str = (stdout_bytes or b"").decode("utf-8", errors="replace")
    stderr_str = (stderr_bytes or b"").decode("utf-8", errors="replace")
    return (proc.returncode, stdout_str, stderr_str, False)


async def _run_git_commit(
    project_path: Path,
    milestone_number: int,
    milestone_path: Path,
    logger: logging.Logger,
) -> Tuple[int, str]:
    title = _milestone_title(milestone_path)
    subject = f"feat: MILESTONE_{milestone_number} - {title}" if title else f"feat: MILESTONE_{milestone_number}"

    rc, _stdout, stderr_str, timed_out = await _run_git(
        project_path, ("git", "add", "."), "git add", logger
    )
    if timed_out:
        return (_GIT_TIMEOUT_RETURNCODE, subject)
    if rc != 0:
        tail = _tail(stderr_str, _PHASE_LOG_TAIL_CHARS)
        logger.error(
            f"git add exited {rc} in {project_path} — no commit written. stderr_tail={tail!r}"
        )
        return (rc, subject)

    rc, stdout_str, stderr_str, timed_out = await _run_git(
        project_path, ("git", "commit", "-m", subject), "git commit", logger
    )
    if timed_out:
        return (_GIT_TIMEOUT_RETURNCODE, subject)
    if rc != 0:
        stdout_tail = _tail(stdout_str, _PHASE_LOG_TAIL_CHARS)
        stderr_tail = _tail(stderr_str, _PHASE_LOG_TAIL_CHARS)
        logger.error(
            f"git commit exited {rc} in {project_path}. "
            f"stdout_tail={stdout_tail!r} stderr_tail={stderr_tail!r}"
        )
        return (rc, subject)
    return (0, subject)


async def _run_git_amend(project_path: Path, logger: logging.Logger) -> int:
    rc, _stdout, stderr_str, timed_out = await _run_git(
        project_path, ("git", "add", "."), "git add", logger
    )
    if timed_out:
        return _GIT_TIMEOUT_RETURNCODE
    if rc != 0:
        tail = _tail(stderr_str, _PHASE_LOG_TAIL_CHARS)
        logger.error(
            f"git add exited {rc} in {project_path} — skipping the amend. stderr_tail={tail!r}"
        )
        return rc

    rc, _stdout, stderr_str, timed_out = await _run_git(
        project_path, ("git", "commit", "--amend", "--no-edit"), "git commit --amend", logger
    )
    if timed_out:
        return _GIT_TIMEOUT_RETURNCODE
    if rc != 0:
        tail = _tail(stderr_str, _PHASE_LOG_TAIL_CHARS)
        logger.error(f"git commit --amend exited {rc} in {project_path}. stderr_tail={tail!r}")
        return rc
    return 0


async def _run_git_intent_to_add(project_path: Path, logger: logging.Logger) -> int:
    rc, _stdout, stderr_str, timed_out = await _run_git(
        project_path, ("git", "add", "--intent-to-add", "."), "git add --intent-to-add", logger
    )
    if timed_out:
        return _GIT_TIMEOUT_RETURNCODE
    if rc != 0:
        tail = _tail(stderr_str, _PHASE_LOG_TAIL_CHARS)
        logger.warning(
            f"git add --intent-to-add exited {rc} in {project_path} — Phase 2 runs without it. "
            f"stderr_tail={tail!r}"
        )
        return rc
    return 0


async def _verify_canonical_commit(
    project_path: Path,
    milestone_number: int,
) -> Tuple[bool, str]:
    proc = None
    try:
        proc = await _spawn_git(project_path, "git", "log", "-1", "--pretty=format:%s")
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(), timeout=_GIT_SUBPROCESS_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        if proc is not None:
            await _kill_and_reap_group(proc)
        return (
            False,
            f"git log timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in {project_path}",
        )
    except OSError as exc:
        return (False, f"git log could not be started: {exc!r}")
    except asyncio.CancelledError:
        if proc is not None:
            await _kill_and_reap_group(proc)
        raise

    stdout_str = (stdout_bytes or b"").decode("utf-8", errors="replace")
    stderr_str = (stderr_bytes or b"").decode("utf-8", errors="replace")
    if proc.returncode != 0:
        return (False, f"git log exited {proc.returncode}: {stderr_str.strip()}")

    head_subject = stdout_str.strip()
    prefix = f"feat: MILESTONE_{milestone_number}"
    matched = head_subject == prefix or head_subject.startswith(prefix + " ")
    return (matched, head_subject)


_OPERATOR_REVIEW_SENTINEL = "OPERATOR REVIEW REQUESTED:"
_OPERATOR_REVIEW_MAX_CHARS = 300
_OPERATOR_REVIEW_EMPTY_SUMMARY = "(no summary given)"


def _extract_operator_review(stdout: str) -> str | None:
    """Return the summary of the last operator-review sentinel line in ``stdout``, else None."""
    summary: str | None = None
    for line in (stdout or "").splitlines():
        stripped = line.strip()
        if stripped.startswith(_OPERATOR_REVIEW_SENTINEL):
            remainder = stripped[len(_OPERATOR_REVIEW_SENTINEL):].strip()
            summary = remainder[:_OPERATOR_REVIEW_MAX_CHARS] if remainder else _OPERATOR_REVIEW_EMPTY_SUMMARY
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
    n = milestone_number
    recovery = config_loader.get_recovery_config()

    # Step 12: Phase 1 (Implement).
    resolved_model = resolve_phase1_model(milestone_number, phase1_model, phase1_model_map, model)
    resolved_effort = resolve_phase1_effort(phase1_effort, effort)
    logger.info(f"MILESTONE {n} Phase 1 model={resolved_model} effort={resolved_effort or 'default'}")
    prompt1 = _build_phase1_prompt(milestone_number, milestone_path)
    started1 = time.monotonic()
    try:
        rc1, stdout1, stderr1, paused1 = await _invoke_with_recovery(
            prompt1,
            project_path=project_path,
            milestone_number=milestone_number,
            phase=1,
            model=resolved_model,
            timeout=timeout,
            recovery=recovery,
            effort=resolved_effort,
        )
    except asyncio.TimeoutError:
        logger.error(
            f"MILESTONE {n} Phase 1 TIMEOUT after {time.monotonic() - started1:.1f}s "
            f"(limit={timeout}s)"
        )
        detail.update({"phase": 1, "returncode": None, "timed_out": True})
        return MilestoneStatus.TIMEOUT
    duration1 = time.monotonic() - started1
    logger.info(
        f"MILESTONE {n} Phase 1 exit_code={rc1} duration={duration1:.1f}s "
        f"stdout_tail={_tail(stdout1, _PHASE_LOG_TAIL_CHARS)!r} "
        f"stderr_tail={_tail(stderr1, _PHASE_LOG_TAIL_CHARS)!r}"
    )
    if paused1:
        detail["phase"] = 1
        detail["returncode"] = rc1
        detail["reason"] = "usage_limit_pause"
        return MilestoneStatus.PAUSED_USAGE_LIMIT
    if rc1 != 0:
        logger.error(
            f"MILESTONE {n} Phase 1 FAILED with exit code {rc1}. "
            f"stderr_tail={_tail(stderr1, _PHASE_LOG_TAIL_CHARS)!r}"
        )
        detail.update({"phase": 1, "returncode": rc1})
        return MilestoneStatus.PHASE1_FAILED

    # Step 13b: intent-to-add, so Phase 2 sees new files in `git diff`.
    try:
        await _run_git_intent_to_add(project_path, logger)
    except Exception as exc:
        logger.warning(f"MILESTONE {n} intent-to-add raised {exc!r} — continuing")

    # Step 14: Phase 2 (Finalize).
    prompt2 = _build_phase2_prompt(milestone_number, milestone_path, stdout1, duration1)
    started2 = time.monotonic()
    try:
        rc2, stdout2, stderr2, paused2 = await _invoke_with_recovery(
            prompt2,
            project_path=project_path,
            milestone_number=milestone_number,
            phase=2,
            model=model,
            timeout=timeout,
            recovery=recovery,
            effort=effort,
        )
    except asyncio.TimeoutError:
        logger.error(
            f"MILESTONE {n} Phase 2 TIMEOUT after {time.monotonic() - started2:.1f}s "
            f"(limit={timeout}s)"
        )
        detail.update({"phase": 2, "returncode": None, "timed_out": True})
        return MilestoneStatus.TIMEOUT
    duration2 = time.monotonic() - started2
    logger.info(
        f"MILESTONE {n} Phase 2 exit_code={rc2} duration={duration2:.1f}s "
        f"stdout_tail={_tail(stdout2, _PHASE_LOG_TAIL_CHARS)!r} "
        f"stderr_tail={_tail(stderr2, _PHASE_LOG_TAIL_CHARS)!r}"
    )
    if paused2:
        detail["phase"] = 2
        detail["returncode"] = rc2
        detail["reason"] = "usage_limit_pause"
        return MilestoneStatus.PAUSED_USAGE_LIMIT
    if rc2 != 0:
        logger.error(
            f"MILESTONE {n} Phase 2 FAILED with exit code {rc2}. "
            f"stderr_tail={_tail(stderr2, _PHASE_LOG_TAIL_CHARS)!r}"
        )
        detail.update({"phase": 2, "returncode": rc2})
        return MilestoneStatus.PHASE2_FAILED

    # Step 14c: operator-review sentinel (the pause itself belongs to the loop).
    review_summary = _extract_operator_review(stdout2)
    if review_summary is not None:
        detail["operator_review"] = review_summary
        logger.warning(f"MILESTONE {n} Phase 2 requested operator review: {review_summary}")

    # Step 14b: engine-authored milestone commit.
    commit_rc, subject = await _run_git_commit(project_path, milestone_number, milestone_path, logger)
    if commit_rc != 0:
        logger.error(
            f"MILESTONE {n} commit FAILED with exit code {commit_rc} "
            f"(subject {subject!r}). Cursor not advanced."
        )
        detail["reason"] = "commit_failed"
        detail["phase"] = 2
        detail["returncode"] = commit_rc
        detail["expected_subject"] = subject
        return MilestoneStatus.PHASE2_FAILED
    logger.info(f"MILESTONE {n} committed: {subject}")

    # Step 15a: canonical-commit verification gate.
    commit_ok, head_subject = await _verify_canonical_commit(project_path, milestone_number)
    if not commit_ok:
        logger.error(
            "PHASE 2 COMPLETION CHECK: FAILED\n"
            f"  expected HEAD subject prefix: feat: MILESTONE_{n}\n"
            f"  actual HEAD subject: {head_subject}\n"
            "Cursor not advanced."
        )
        detail["phase"] = 2
        detail["returncode"] = -1
        detail["reason"] = "missing_canonical_commit"
        detail["written_subject"] = subject
        detail["expected_prefix"] = f"feat: MILESTONE_{n}"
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
    thread_uuid = str(uuid.UUID(thread_id))

    project_root = _resolve_project_root()
    project_path = project_root / "data" / project_name
    milestones_dir = project_path / ".ai" / "milestones"
    db_path = project_root / "data" / "threads.db"

    if not project_path.is_dir():
        raise FileNotFoundError(f"project directory not found: {project_path}")
    if not milestones_dir.is_dir():
        raise FileNotFoundError(f"milestones directory not found: {milestones_dir}")

    container_name = container_name or f"{project_name}-delta-1"
    if model is None:
        model = config_loader.get_default_claude_model()
    if effort is None:
        effort = config_loader.get_default_claude_effort()

    repo = persistence.ThreadRepository(db_path=str(db_path.absolute()))
    try:
        thread = await repo.read(thread_uuid)
        if thread is None:
            logger.warning(
                f"thread {thread_uuid} not found in {db_path} — seeding a new row "
                "(no Plan CLI seed for this UUID)"
            )
            thread = await repo.create(uuid=thread_uuid)

        entry = _read_operator_review(project_path)
        cursor = _read_cursor(project_path)
        if entry is not None and cursor is not None and entry["milestone"] <= cursor:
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

            if status == MilestoneStatus.COMPLETE:
                state = _read_state(project_path)
                state["last_processed_milestone"] = milestone_number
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
                    state = _read_state(project_path)
                    state["operator_review"] = {
                        "milestone": milestone_number,
                        "summary": detail["operator_review"],
                    }
                    _write_state(project_path, state)
                    logger.error(
                        f"===== FOREMAN PAUSED (operator review) — milestone {milestone_number} ===== "
                        f"{detail['operator_review']}. Milestone {milestone_number} is committed and "
                        f"the cursor advanced; read .ai/RETROSPECTIVE.md § \"Operator Review Requested\" "
                        f"for milestone {milestone_number}, act, and re-run the Foreman to resume from "
                        f"milestone {milestone_number + 1}. ======"
                    )
                    return 2

        return 0
    finally:
        await repo.close()
