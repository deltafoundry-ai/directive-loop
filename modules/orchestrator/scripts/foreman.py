"""Operator CLI: run the Foreman build loop for a thread against a built target."""

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _p in [str(_HERE.parent / "src"), str(_HERE.parent.parent / "core" / "src")]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

from dotenv import load_dotenv

load_dotenv()

import argparse
import asyncio
import json
import logging
import re
import uuid

import app.core.config_loader as config_loader
import app.orchestrator.foreman as foreman_engine
from app.core.config_loader import get_default_claude_model, get_foreman_timeout

logger = logging.getLogger(__name__)

_LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"

_PROJECT_NAME_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z")


def setup_logging() -> logging.Logger:
    """Configure root (stderr, ERROR), the engine package (INFO) and the script logger."""
    logging.basicConfig(
        level=logging.ERROR, format=_LOG_FORMAT, datefmt=_LOG_DATEFMT
    )
    engine_package = foreman_engine.__name__.rpartition(".")[0]
    logging.getLogger(engine_package).setLevel(logging.INFO)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_LOG_DATEFMT))
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


def load_phase1_model_map(path: str | None) -> dict | None:
    """Load and normalize a phase-1 model routing file; fail loud on any defect."""
    if path is None:
        return None
    map_path = Path(path)
    if not map_path.exists():
        raise ValueError(f"Phase-1 model map not found: {path}")
    if map_path.is_dir():
        raise ValueError(f"Phase-1 model map is a directory: {path}")
    try:
        text = map_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Phase-1 model map is not valid UTF-8: {path}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Phase-1 model map is not valid JSON: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Phase-1 model map must be a JSON object: {path}")
    result: dict = {}
    for key, value in data.items():
        key_text = str(key)
        if key_text.startswith("_"):
            continue
        if not isinstance(value, str):
            raise ValueError(
                f"Phase-1 model map value for key {key_text!r} must be a string: {path}"
            )
        if key_text == "default":
            result["default"] = value
            continue
        try:
            result[int(key_text)] = value
        except ValueError as exc:
            raise ValueError(
                f"Phase-1 model map key {key_text!r} must be an integer, "
                f"'default' or an '_' comment: {path}"
            ) from exc
    return result


def validate_thread_id(thread_id: str) -> None:
    try:
        uuid.UUID(thread_id)
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError(f"Invalid thread UUID: {thread_id}") from exc


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments (``None`` falls back to ``sys.argv[1:]``)."""
    parser = argparse.ArgumentParser(
        description="Run the Foreman build loop for a thread against a target project."
    )
    tokens = list(sys.argv[1:] if argv is None else argv)
    for index, token in enumerate(tokens):
        if token == "--project" or token.startswith("--project="):
            if token == "--project":
                value = tokens[index + 1] if index + 1 < len(tokens) else ""
            else:
                value = token.split("=", 1)[1]
            parser.error(f"--project is not a flag; did you mean --build {value}?")
    parser.add_argument(
        "--thread",
        "--thread-id",
        dest="thread",
        type=str,
        required=True,
        help="Thread ID (UUID). --thread-id is an accepted alias.",
    )
    parser.add_argument(
        "--build",
        dest="build",
        type=str,
        required=True,
        help="Bare name of the build (the directory under data/).",
    )
    parser.add_argument(
        "--container",
        dest="container",
        type=str,
        required=False,
        default=None,
        help="Docker container name (engine default: <build>-delta-1).",
    )
    parser.add_argument(
        "--model",
        dest="model",
        type=str,
        default=get_default_claude_model(),
        help="Claude model for the coding agent.",
    )
    parser.add_argument(
        "--phase1-model",
        dest="phase1_model",
        type=str,
        default=None,
        help="Claude model for Phase 1 (overrides --model).",
    )
    parser.add_argument(
        "--phase1-model-map",
        dest="phase1_model_map",
        type=str,
        default=None,
        help="JSON file mapping milestone number (or 'default') to a Phase 1 model.",
    )
    parser.add_argument(
        "--effort",
        dest="effort",
        type=str,
        default=config_loader.get_default_claude_effort(),
        choices=config_loader.CLAUDE_EFFORT_LEVELS,
        help="Claude reasoning effort level.",
    )
    parser.add_argument(
        "--phase1-effort",
        dest="phase1_effort",
        type=str,
        default=None,
        choices=config_loader.CLAUDE_EFFORT_LEVELS,
        help="Claude reasoning effort level for Phase 1 (overrides --effort).",
    )
    parser.add_argument(
        "--timeout",
        dest="timeout",
        type=int,
        default=get_foreman_timeout(),
        help="Per-phase timeout in seconds.",
    )
    parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=False,
        help="Print the execution plan without running anything.",
    )
    return parser.parse_args(argv)


async def run_dry_run(thread_id: str, project_name: str, logger: logging.Logger) -> int:
    project_root = foreman_engine._resolve_project_root()
    project_path = project_root / "data" / project_name
    milestones_dir = project_path / ".ai" / "milestones"
    logger.info(f"Dry run for thread {thread_id} against {project_path}")
    milestones = foreman_engine.discover_milestones(
        milestones_dir, project_path=project_path
    )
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
    logger.info(
        f"Starting foreman for project '{project_name}' (thread={thread_id}, "
        f"container={container_name}, model={model}, "
        f"effort={effort or 'default'}, "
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
    log = setup_logging()
    args = parse_arguments(argv)
    validate_thread_id(args.thread)
    project_root = foreman_engine._resolve_project_root()
    project_path = project_root / "data" / args.build
    if not project_path.is_dir():
        log.error(f"Project directory not found: {project_path}")
        return 1
    if not _PROJECT_NAME_RE.match(args.build):
        raise ValueError(f"Invalid project name: {args.build}")
    phase1_model_map = load_phase1_model_map(args.phase1_model_map)
    if args.dry_run:
        return await run_dry_run(
            thread_id=args.thread, project_name=args.build, logger=log
        )
    return await run_execution(
        thread_id=args.thread,
        project_name=args.build,
        container_name=args.container,
        model=args.model,
        timeout=args.timeout,
        phase1_model=args.phase1_model,
        phase1_model_map=phase1_model_map,
        logger=log,
        effort=args.effort,
        phase1_effort=args.phase1_effort,
    )


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
