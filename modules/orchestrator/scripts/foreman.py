"""Operator-facing Foreman CLI.

Usage:
    python modules/orchestrator/scripts/foreman.py --thread <uuid> --project <name> [--dry-run]

The engine (``app.orchestrator.foreman``) is library-only; this wrapper is the sole CLI surface.
"""

import argparse
import asyncio
import json
import logging
import re
import sys
import uuid
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _p in [str(_HERE.parent / "src"), str(_HERE.parent.parent / "core" / "src")]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

import app.core.config_loader as config_loader  # noqa: E402
import app.orchestrator.foreman as foreman_engine  # noqa: E402
from app.core.config_loader import (  # noqa: E402
    get_default_claude_model,
    get_foreman_timeout,
)

_LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"

logger = logging.getLogger(__name__)

_PROJECT_NAME_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z")


def setup_logging() -> logging.Logger:
    """Configure root (ERROR), the engine package (INFO) and the script logger; return the latter."""
    logging.basicConfig(level=logging.ERROR, format=_LOG_FORMAT, datefmt=_LOG_DATEFMT)

    engine_package = foreman_engine.__name__.rpartition(".")[0]
    logging.getLogger(engine_package).setLevel(logging.INFO)

    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_LOG_DATEFMT))
        logger.addHandler(handler)
    return logger


def validate_thread_id(thread_id: str) -> None:
    """Raise ``ValueError`` unless ``thread_id`` parses as a UUID."""
    try:
        uuid.UUID(thread_id)
    except (ValueError, AttributeError, TypeError):
        raise ValueError(f"Invalid thread UUID: {thread_id}")


def load_phase1_model_map(path: str | None) -> dict | None:
    """Load a phase-1 model map file; ``None`` in, ``None`` out; fail loud otherwise."""
    if path is None:
        return None
    if not Path(path).is_file():
        raise ValueError(f"Phase-1 model map file not found: {path}")
    try:
        text = Path(path).read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"Phase-1 model map is not valid UTF-8: {path}")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Phase-1 model map is not valid JSON ({exc}): {path}")
    if not isinstance(data, dict):
        raise ValueError(f"Phase-1 model map must be a JSON object: {path}")

    result: dict = {}
    for key, value in data.items():
        key_text = str(key)
        if key_text.startswith("_"):
            continue
        if key_text == "default":
            norm_key: int | str = "default"
        else:
            try:
                norm_key = int(key_text)
            except ValueError:
                raise ValueError(
                    f"Phase-1 model map key {key_text!r} is neither a milestone number "
                    f"nor 'default': {path}"
                )
        if not isinstance(value, str):
            raise ValueError(
                f"Phase-1 model map value for key {key_text!r} must be a string, "
                f"got {type(value).__name__}: {path}"
            )
        result[norm_key] = value
    return result


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments (``None`` reads ``sys.argv[1:]``)."""
    parser = argparse.ArgumentParser(description="Run the Foreman against a project's milestones.")
    parser.add_argument(
        "--thread",
        "--thread-id",
        dest="thread",
        required=True,
        help="Thread ID (UUID). --thread-id is an accepted alias.",
    )
    parser.add_argument("--project", required=True, type=str, help="Target project name")
    parser.add_argument(
        "--container",
        required=False,
        default=None,
        type=str,
        help="Target container name (engine default: <project>-delta-1)",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=get_default_claude_model(),
        help="Claude model for the coding agent",
    )
    parser.add_argument(
        "--phase1-model",
        dest="phase1_model",
        type=str,
        default=None,
        help="Model override for Phase 1 of every milestone",
    )
    parser.add_argument(
        "--phase1-model-map",
        dest="phase1_model_map",
        type=str,
        default=None,
        help="Path to a JSON file mapping milestone numbers (or 'default') to Phase-1 models",
    )
    parser.add_argument(
        "--effort",
        type=str,
        default=config_loader.get_default_claude_effort(),
        choices=config_loader.CLAUDE_EFFORT_LEVELS,
        help="Claude effort level",
    )
    parser.add_argument(
        "--phase1-effort",
        dest="phase1_effort",
        type=str,
        default=None,
        choices=config_loader.CLAUDE_EFFORT_LEVELS,
        help="Effort level override for Phase 1",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=get_foreman_timeout(),
        help="Per-invocation timeout in seconds",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Print the execution plan without running anything",
    )
    return parser.parse_args(argv)


async def run_dry_run(thread_id: str, project_name: str, logger: logging.Logger) -> int:
    """Print the milestones the Foreman would process; awaits nothing."""
    project_path = foreman_engine._resolve_project_root() / "data" / project_name
    milestones_dir = project_path / ".ai" / "milestones"
    logger.info(f"Dry run for thread {thread_id} against {project_path}")
    milestones = foreman_engine.discover_milestones(milestones_dir, project_path=project_path)
    print(f"Execution plan for project '{project_name}':")
    for milestone_number, milestone_path in milestones:
        print(f"  {milestone_number}. {milestone_path.name}")
    return 0


async def run_execution(
    thread_id: str,
    project_name: str,
    container_name: str | None,
    model: str,
    timeout: int,
    phase1_model: str | None,
    phase1_model_map: dict | None,
    logger: logging.Logger,
    *,
    effort: str | None = None,
    phase1_effort: str | None = None,
) -> int:
    """Delegate to ``run_foreman`` and return its exit code."""
    logger.info(
        f"Starting foreman for project '{project_name}' (thread={thread_id}, "
        f"container={container_name}, model={model}, effort={effort or 'default'}, "
        f"phase1_effort={phase1_effort or 'default'}, timeout={timeout}s)"
    )
    exit_code = await foreman_engine.run_foreman(
        thread_id=thread_id,
        project_name=project_name,
        container_name=container_name,
        model=model,
        timeout=timeout,
        phase1_model=phase1_model,
        phase1_model_map=phase1_model_map,
        effort=effort,
        phase1_effort=phase1_effort,
    )
    logger.info(f"Foreman finished with exit code {exit_code}")
    return exit_code


async def main(argv: list[str] | None = None) -> int:
    """Run the Foreman CLI; return the process exit code."""
    logger = setup_logging()
    args = parse_arguments(argv)
    validate_thread_id(args.thread)

    project_path = foreman_engine._resolve_project_root() / "data" / args.project
    if not project_path.is_dir():
        logger.error(f"Project directory not found: {project_path}")
        return 1
    if not _PROJECT_NAME_RE.match(args.project):
        raise ValueError(f"Invalid project name: {args.project}")

    phase1_model_map = load_phase1_model_map(args.phase1_model_map)

    if args.dry_run:
        return await run_dry_run(args.thread, args.project, logger)
    return await run_execution(
        thread_id=args.thread,
        project_name=args.project,
        container_name=args.container,
        model=args.model,
        timeout=args.timeout,
        phase1_model=args.phase1_model,
        phase1_model_map=phase1_model_map,
        logger=logger,
        effort=args.effort,
        phase1_effort=args.phase1_effort,
    )


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
