"""Foreman engine core: discovery, cursor state, thread lifecycle, and the milestone loop.

Library-only. The per-milestone execution body (``_run_milestone``) and the commit
amend (``_run_git_amend``) are declared seams filled in by later milestones.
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
import app.core.tools as tools  # noqa: F401  (bound for the M26 execution body)
import app.orchestrator.observability as observability

logger = logging.getLogger(__name__)

_MILESTONE_RE = re.compile(r"^MILESTONE_(\d+)\.md$")

_CODING_PERSONA_RELPATH = Path("blueprints") / "personas" / "CLAUDE_CODING_AGENT.md"

_USAGE_WAIT_BUFFER_SECONDS: int = 15
_USAGE_WAIT_MAX_CYCLES: int = 2

_CLI_CLASSIFY_STDOUT_TAIL_CHARS: int = 500

_GIT_SUBPROCESS_TIMEOUT_SECONDS: int = 10
_GIT_REAP_TIMEOUT_SECONDS: int = 2
_GIT_TIMEOUT_RETURNCODE: int = 124
_COMMIT_TITLE_MAX_CHARS: int = 60
_PHASE_LOG_TAIL_CHARS: int = 500
_PHASE1_CONTEXT_TAIL_CHARS: int = 4000
_PHASE1_PERF_FLAG_THRESHOLD: float = 300.0
_COMMIT_TITLE_HEADING_RE = re.compile(
    r"^#{2,4}[ \t]+Milestone[ \t]+\d+[ \t]*[:\-—][ \t]*([^\n]+)$", re.MULTILINE
)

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


def classify_cli_failure(returncode: int, stdout: str, stderr: str) -> _CliFailureClass:
    if returncode == 0:
        return _CliFailureClass.FATAL
    haystack = f"{stderr}\n{stdout[-_CLI_CLASSIFY_STDOUT_TAIL_CHARS:]}".lower()
    if any(sig in haystack for sig in _CLI_USAGE_LIMIT_SIGNATURES):
        return _CliFailureClass.USAGE_LIMIT
    if any(sig in haystack for sig in _CLI_TRANSIENT_API_SIGNATURES):
        return _CliFailureClass.TRANSIENT_API
    return _CliFailureClass.FATAL


def _parse_usage_reset_seconds(stdout: str, stderr: str = "") -> int | None:
    haystack = f"{stderr}\n{stdout[-_CLI_CLASSIFY_STDOUT_TAIL_CHARS:]}"
    for pattern in _USAGE_RESET_PATTERNS:
        match = pattern.search(haystack)
        if match is None:
            continue
        amount_str, unit_str = match.group(1), match.group(2)
        multiplier = _UNIT_SECONDS[unit_str.lower()] if unit_str else 1
        return int(amount_str) * multiplier
    return None


async def _invoke_with_recovery(
    prompt: str,
    *,
    project_path: Path,
    milestone_number: int,
    phase: int,
    model: str | None,
    timeout: int | None,
    recovery: "config_loader.RecoveryConfig",
    effort: str | None = None,
) -> Tuple[int, str, str, bool]:
    persona_file = str(Path(project_path) / _CODING_PERSONA_RELPATH)
    attempt = 0
    usage_wait_cycles = 0

    while True:
        rc, stdout, stderr = await tools.invoke_claude_cli(
            prompt,
            project_path=str(project_path),
            model=model,
            timeout=timeout,
            effort=effort,
            persona_file=persona_file,
        )
        if rc == 0:
            return rc, stdout, stderr, False

        failure = classify_cli_failure(rc, stdout, stderr)

        if failure == _CliFailureClass.TRANSIENT_API:
            if attempt >= recovery.api_retry_max:
                return rc, stdout, stderr, False
            delay = recovery.api_retry_base_delay_seconds * (3 ** attempt)
            logger.warning(
                f"MILESTONE {milestone_number} Phase {phase} transient API error (rc={rc}). Retrying in {delay}s (attempt {attempt + 1}/{recovery.api_retry_max})..."
            )
            await asyncio.sleep(delay)
            attempt += 1
            continue

        if failure == _CliFailureClass.USAGE_LIMIT:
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
                    f"MILESTONE {milestone_number} Phase {phase} usage limit detected. Waiting {wait_seconds}s (cycle {k}/{_USAGE_WAIT_MAX_CYCLES})..."
                )
                await asyncio.sleep(wait_seconds)
                usage_wait_cycles += 1
                continue
            reset_display = "unknown" if reset_seconds is None else f"{reset_seconds}s"
            logger.error(
                f"===== FOREMAN PAUSED (usage limit) — milestone {milestone_number} Phase {phase} ===== reset={reset_display} cap={cap_seconds}s. Cursor NOT advanced; re-run the Foreman to resume from milestone {milestone_number}. ======"
            )
            return rc, stdout, stderr, True

        return rc, stdout, stderr, False


def _app_root_exists() -> bool:
    return Path("/app").exists()


def _resolve_project_root() -> Path:
    env_root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if env_root:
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
    if phase1_model_map is not None:
        if phase1_model_map.get(milestone_number) is not None:
            return phase1_model_map[milestone_number]
        if phase1_model_map.get("default") is not None:
            return phase1_model_map["default"]
    if phase1_model is not None:
        return phase1_model
    return model


def resolve_phase1_effort(phase1_effort: str | None, effort: str | None) -> str | None:
    return phase1_effort if phase1_effort is not None else effort


def _state_file(project_path: Path) -> Path:
    return project_path / ".ai" / "foreman_state.json"


def _write_state(project_path: Path, state: dict) -> None:
    ai_dir = project_path / ".ai"
    ai_dir.mkdir(parents=True, exist_ok=True)
    tmp = ai_dir / "foreman_state.json.tmp"
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, ai_dir / "foreman_state.json")


def _read_state(project_path: Path) -> dict:
    path = _state_file(project_path)
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _read_cursor(project_path: Path) -> int | None:
    value = _read_state(project_path).get("last_processed_milestone")
    return value if _is_int(value) else None


def _read_operator_review(project_path: Path) -> dict | None:
    entry = _read_state(project_path).get("operator_review")
    if isinstance(entry, dict) and _is_int(entry.get("milestone")):
        return entry
    return None


def _clear_operator_review(project_path: Path) -> None:
    state = _read_state(project_path)
    state.pop("operator_review", None)
    _write_state(project_path, state)


def discover_milestones(
    milestones_dir: Path, project_path: Path | None = None
) -> List[Tuple[int, Path]]:
    found: List[Tuple[int, Path]] = []
    for entry in Path(milestones_dir).iterdir():
        match = _MILESTONE_RE.match(entry.name)
        if match:
            found.append((int(match.group(1)), entry))
    found.sort(key=lambda item: item[0])
    if project_path is not None:
        cursor = _read_cursor(project_path)
        if cursor is not None:
            found = [item for item in found if item[0] > cursor]
    return found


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
    # `thread_id` and `container_name` are seam parameters the loop passes by keyword;
    # no phase shells into the container, so this body does not consume them.
    resolved_phase1_model = resolve_phase1_model(
        milestone_number, phase1_model, phase1_model_map, model
    )
    resolved_phase1_effort = resolve_phase1_effort(phase1_effort, effort)
    logger.info(
        f"MILESTONE {milestone_number} Phase 1 model={resolved_phase1_model} "
        f"effort={resolved_phase1_effort or 'default'}"
    )
    prompt1 = _build_phase1_prompt(milestone_number, milestone_path)
    recovery = config_loader.get_recovery_config()

    started = time.monotonic()
    try:
        rc, stdout, stderr, paused = await _invoke_with_recovery(
            prompt1,
            project_path=project_path,
            milestone_number=milestone_number,
            phase=1,
            model=resolved_phase1_model,
            timeout=timeout,
            recovery=recovery,
            effort=resolved_phase1_effort,
        )
    except asyncio.TimeoutError:
        duration = time.monotonic() - started
        detail["phase"] = 1
        detail["returncode"] = None
        detail["timed_out"] = True
        logger.error(
            f"MILESTONE {milestone_number} Phase 1 TIMEOUT after {duration:.1f}s (limit={timeout}s)"
        )
        return MilestoneStatus.TIMEOUT
    duration = time.monotonic() - started
    logger.info(
        f"MILESTONE {milestone_number} Phase 1 exit_code={rc} duration={duration:.1f}s "
        f"stdout_tail={_tail(stdout, _PHASE_LOG_TAIL_CHARS)!r} "
        f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
    )
    if paused:
        detail["phase"] = 1
        detail["returncode"] = rc
        detail["reason"] = "usage_limit_pause"
        return MilestoneStatus.PAUSED_USAGE_LIMIT
    if rc != 0:
        detail["phase"] = 1
        detail["returncode"] = rc
        logger.error(
            f"MILESTONE {milestone_number} Phase 1 FAILED with exit code {rc}. "
            f"stderr_tail={_tail(stderr, _PHASE_LOG_TAIL_CHARS)!r}"
        )
        return MilestoneStatus.PHASE1_FAILED

    prompt2 = _build_phase2_prompt(milestone_number, milestone_path, stdout, duration)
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
        duration2 = time.monotonic() - started2
        detail["phase"] = 2
        detail["returncode"] = None
        detail["timed_out"] = True
        logger.error(
            f"MILESTONE {milestone_number} Phase 2 TIMEOUT after {duration2:.1f}s (limit={timeout}s)"
        )
        return MilestoneStatus.TIMEOUT
    duration2 = time.monotonic() - started2
    logger.info(
        f"MILESTONE {milestone_number} Phase 2 exit_code={rc2} duration={duration2:.1f}s "
        f"stdout_tail={_tail(stdout2, _PHASE_LOG_TAIL_CHARS)!r} "
        f"stderr_tail={_tail(stderr2, _PHASE_LOG_TAIL_CHARS)!r}"
    )
    if paused2:
        detail["phase"] = 2
        detail["returncode"] = rc2
        detail["reason"] = "usage_limit_pause"
        return MilestoneStatus.PAUSED_USAGE_LIMIT
    if rc2 != 0:
        detail["phase"] = 2
        detail["returncode"] = rc2
        logger.error(
            f"MILESTONE {milestone_number} Phase 2 FAILED with exit code {rc2}. "
            f"stderr_tail={_tail(stderr2, _PHASE_LOG_TAIL_CHARS)!r}"
        )
        return MilestoneStatus.PHASE2_FAILED

    review_summary = _extract_operator_review(stdout2)
    if review_summary is not None:
        detail["operator_review"] = review_summary
        logger.warning(
            f"MILESTONE {milestone_number} Phase 2 requested operator review: {review_summary}"
        )

    commit_rc, commit_subject = await _run_git_commit(
        project_path, milestone_number, milestone_path, logger
    )
    if commit_rc != 0:
        detail["reason"] = "commit_failed"
        detail["phase"] = 2
        detail["returncode"] = commit_rc
        detail["expected_subject"] = commit_subject
        logger.error(
            f"MILESTONE {milestone_number} commit FAILED with exit code {commit_rc} "
            f"(subject {commit_subject!r}). Cursor not advanced."
        )
        return MilestoneStatus.PHASE2_FAILED
    logger.info(f"MILESTONE {milestone_number} committed: {commit_subject}")

    commit_ok, head_subject = await _verify_canonical_commit(project_path, milestone_number)
    if not commit_ok:
        detail["phase"] = 2
        detail["returncode"] = -1
        detail["reason"] = "missing_canonical_commit"
        detail["written_subject"] = commit_subject
        detail["expected_prefix"] = f"feat: MILESTONE_{milestone_number}"
        detail["head_subject"] = head_subject
        logger.error(
            f"PHASE 2 COMPLETION CHECK: FAILED\n"
            f"  expected HEAD subject prefix: feat: MILESTONE_{milestone_number}\n"
            f"  actual HEAD subject: {head_subject}\n"
            f"Cursor not advanced."
        )
        return MilestoneStatus.PHASE2_FAILED
    logger.info(f"PHASE 2 COMPLETION CHECK: PASSED (HEAD: {head_subject})")
    return MilestoneStatus.COMPLETE


_OPERATOR_REVIEW_SENTINEL = "OPERATOR REVIEW REQUESTED:"
_OPERATOR_REVIEW_MAX_CHARS = 300


def _extract_operator_review(stdout: str) -> str | None:
    found: str | None = None
    for line in (stdout or "").splitlines():
        stripped = line.strip()
        if stripped.startswith(_OPERATOR_REVIEW_SENTINEL):
            found = stripped[len(_OPERATOR_REVIEW_SENTINEL):].strip()
    if found is None:
        return None
    if found == "":
        return "(no summary given)"
    return found[:_OPERATOR_REVIEW_MAX_CHARS]


def _tail(text: str | None, limit: int) -> str:
    return (text or "")[-limit:]


def _build_phase1_prompt(milestone_number: int, milestone_path: Path) -> str:
    spec_path = Path(milestone_path).absolute()
    return (
        "# Directive Content\n"
        "\n"
        f"Implement all technical tasks for Milestone {milestone_number}.\n"
        "\n"
        "The milestone specification is the file at:\n"
        f"{spec_path}\n"
        "\n"
        "Read that file first. It is the authoritative bounding box for this\n"
        "work, and its content is deliberately NOT reproduced here.\n"
        "\n"
        "# Supplementary Context\n"
        "\n"
        "This invocation is Phase 1 (Implement) of the Two-Phase Milestone\n"
        "Execution Protocol described in your coding-agent persona. Follow that\n"
        "protocol's \"Phase 1: The 'Implement' Command\" sub-section exactly.\n"
        "\n"
        "# Output Instructions\n"
        "\n"
        f"Implement Milestone {milestone_number}'s technical tasks, then write\n"
        "and run tests that verify your work, running them the way your\n"
        "coding-agent persona says to run tests. Stop without committing:\n"
        "the engine writes this milestone's commit itself. Discharge Phase 1's\n"
        "obligations under the Two-Phase Protocol and then stop; Phase 2 is\n"
        "dispatched as a separate invocation.\n"
    )


def _build_phase2_prompt(
    milestone_number: int,
    milestone_path: Path,
    phase1_stdout: str,
    phase1_duration: float,
) -> str:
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
        "This invocation is Phase 2 (Finalize) of the Two-Phase Milestone\n"
        "Execution Protocol described in your coding-agent persona. Follow that\n"
        "protocol's Phase 2 sub-section exactly.\n"
        "\n"
        "Phase 1 was a separate invocation. Its work is uncommitted in the\n"
        "working tree: inspect it with `git status` and `git diff`. HEAD is the\n"
        "previous milestone.\n"
        "\n"
        f"Phase 1 completed in {phase1_duration:.1f}s. The trailing output of\n"
        "Phase 1 was:\n"
        "\n"
        f"```\n{tail}\n```\n"
        "\n"
        "# Output Instructions\n"
        "\n"
        "Add a new entry to the top of `.ai/RETROSPECTIVE.md`, directly below\n"
        "the `# Retrospective Log` title, using your persona's Retrospective\n"
        "Format section. Reflect on the Phase 1 output above in the entry's\n"
        "`Phase 1 Execution Analysis` section. If one of the persona's operator\n"
        "review triggers holds, end your final message with the\n"
        "`OPERATOR REVIEW REQUESTED: <one line>` sentinel line.\n"
        "\n"
        "Then stop: do NOT commit and do not stage anything. The engine writes\n"
        "this milestone's commit once this invocation returns.\n"
    )
    if phase1_duration > _PHASE1_PERF_FLAG_THRESHOLD:
        prompt += (
            f"\nNOTE: Phase 1 took {phase1_duration:.1f}s (exceeds 300s threshold). "
            "Reflect on this in the retrospective's 'Phase 1 Execution Analysis' "
            "section.\n"
        )
    return prompt


def _milestone_title(milestone_path: Path) -> str | None:
    try:
        text = Path(milestone_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    m = _COMMIT_TITLE_HEADING_RE.search(text)
    if m is None:
        return None
    title = m.group(1).replace("`", "")
    title = " ".join(title.split())
    title = title[:_COMMIT_TITLE_MAX_CHARS].strip()
    return title or None


async def _git_exec(project_path: Path, *argv: str) -> Tuple[int, str, str]:
    """Run one git call; on timeout or cancellation kill its process group and reap.

    Raises ``asyncio.TimeoutError`` after the kill on a hang, re-raises
    ``asyncio.CancelledError`` after the kill, and lets a spawn ``OSError`` propagate.
    """
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(project_path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=_GIT_SUBPROCESS_TIMEOUT_SECONDS
        )
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=_GIT_REAP_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            pass
        raise
    return (
        proc.returncode,
        (stdout or b"").decode("utf-8", errors="replace"),
        (stderr or b"").decode("utf-8", errors="replace"),
    )


async def _run_git_commit(
    project_path: Path,
    milestone_number: int,
    milestone_path: Path,
    logger: logging.Logger,
) -> Tuple[int, str]:
    title = _milestone_title(milestone_path)
    subject = f"feat: MILESTONE_{milestone_number}"
    if title:
        subject = f"{subject} - {title}"

    try:
        rc, _stdout_text, stderr_text = await _git_exec(project_path, "git", "add", ".")
    except asyncio.TimeoutError:
        logger.error(
            f"git add timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in {project_path} — killed."
        )
        return _GIT_TIMEOUT_RETURNCODE, subject
    if rc != 0:
        logger.error(
            f"git add exited {rc} in {project_path} — no commit written. "
            f"stderr_tail={_tail(stderr_text, _PHASE_LOG_TAIL_CHARS)!r}"
        )
        return rc, subject

    try:
        rc, stdout_text, stderr_text = await _git_exec(
            project_path, "git", "commit", "-m", subject
        )
    except asyncio.TimeoutError:
        logger.error(
            f"git commit timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in {project_path} — killed."
        )
        return _GIT_TIMEOUT_RETURNCODE, subject
    if rc != 0:
        logger.error(
            f"git commit exited {rc} in {project_path}. "
            f"stdout_tail={_tail(stdout_text, _PHASE_LOG_TAIL_CHARS)!r} "
            f"stderr_tail={_tail(stderr_text, _PHASE_LOG_TAIL_CHARS)!r}"
        )
        return rc, subject
    return 0, subject


async def _run_git_amend(
    project_path: Path,
    logger: logging.Logger,
) -> int:
    try:
        rc, _stdout_text, stderr_text = await _git_exec(project_path, "git", "add", ".")
    except asyncio.TimeoutError:
        logger.error(
            f"git add timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in {project_path} — killed."
        )
        return _GIT_TIMEOUT_RETURNCODE
    if rc != 0:
        logger.error(
            f"git add exited {rc} in {project_path} — skipping the amend. "
            f"stderr_tail={_tail(stderr_text, _PHASE_LOG_TAIL_CHARS)!r}"
        )
        return rc

    try:
        rc, _stdout_text, stderr_text = await _git_exec(
            project_path, "git", "commit", "--amend", "--no-edit"
        )
    except asyncio.TimeoutError:
        logger.error(
            f"git commit --amend timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in {project_path} — killed."
        )
        return _GIT_TIMEOUT_RETURNCODE
    if rc != 0:
        logger.error(
            f"git commit --amend exited {rc} in {project_path}. "
            f"stderr_tail={_tail(stderr_text, _PHASE_LOG_TAIL_CHARS)!r}"
        )
        return rc
    return 0


async def _verify_canonical_commit(
    project_path: Path, milestone_number: int
) -> Tuple[bool, str]:
    try:
        rc, stdout_text, stderr_text = await _git_exec(
            project_path, "git", "log", "-1", "--pretty=format:%s"
        )
    except asyncio.TimeoutError:
        return (
            False,
            f"git log timed out after {_GIT_SUBPROCESS_TIMEOUT_SECONDS}s in {project_path}",
        )
    except OSError as exc:
        return False, f"git log could not be started: {exc!r}"
    if rc != 0:
        return False, f"git log exited {rc}: {stderr_text.strip()}"
    head_subject = stdout_text.strip()
    prefix = f"feat: MILESTONE_{milestone_number}"
    matched = head_subject == prefix or head_subject.startswith(prefix + " ")
    return matched, head_subject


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
                f"thread {thread_uuid} not found in {db_path} — seeding a new row (no Plan CLI seed for this UUID)"
            )
            thread = await repo.create(uuid=thread_uuid)

        entry = _read_operator_review(project_path)
        cursor = _read_cursor(project_path)
        if entry is not None and cursor is not None and entry["milestone"] <= cursor:
            logger.info(
                f"Resuming past operator review requested at milestone {entry['milestone']}"
            )
            _clear_operator_review(project_path)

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
                thread_id,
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

            end_payload = {
                "milestone_index": milestone_number,
                "milestone_name": milestone_path.stem,
                "status": status.value,
                "duration_seconds": elapsed,
                **detail,
            }

            if status == MilestoneStatus.PAUSED_USAGE_LIMIT:
                await observability.log_event(
                    project_path=str(project_path),
                    thread_id=thread_uuid,
                    event_type=observability.MILESTONE_END,
                    payload=end_payload,
                )
                thread.status = MilestoneStatus.PAUSED_USAGE_LIMIT.value
                await repo.update(thread)
                return 2

            if status in (
                MilestoneStatus.PHASE1_FAILED,
                MilestoneStatus.PHASE2_FAILED,
                MilestoneStatus.TIMEOUT,
            ):
                await observability.log_event(
                    project_path=str(project_path),
                    thread_id=thread_uuid,
                    event_type=observability.MILESTONE_END,
                    payload=end_payload,
                )
                thread.status = status.value
                await repo.update(thread)
                return 1

            # COMPLETE
            await observability.log_event(
                project_path=str(project_path),
                thread_id=thread_uuid,
                event_type=observability.MILESTONE_END,
                payload=end_payload,
            )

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
                summary = detail["operator_review"]
                state = _read_state(project_path)
                state["operator_review"] = {
                    "milestone": milestone_number,
                    "summary": summary,
                }
                _write_state(project_path, state)
                logger.error(
                    f"===== FOREMAN PAUSED (operator review) — milestone {milestone_number} ===== {summary}. Milestone {milestone_number} is committed and the cursor advanced; read .ai/RETROSPECTIVE.md § \"Operator Review Requested\" for milestone {milestone_number}, act, and re-run the Foreman to resume from milestone {milestone_number + 1}. ======"
                )
                return 2

        return 0
    finally:
        await repo.close()
