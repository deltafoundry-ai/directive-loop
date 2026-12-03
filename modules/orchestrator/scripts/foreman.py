"""Operator-facing Foreman CLI.

The sole executable entry point for the Foreman engine (``app.orchestrator.foreman``),
which is library-only. Parses the console arguments, configures dual-sink logging on
stderr, and dispatches either a dry run or a live execution.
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
_PROJECT_NAME_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z")

logger = logging.getLogger(__name__)


def setup_logging() -> logging.Logger:
    """Configure root (ERROR), the engine package (INFO) and the script logger; return the latter."""
    logging.basicConfig(level=logging.ERROR, format=_LOG_FORMAT, datefmt=_LOG_DATEFMT)
    engine_package = foreman_engine.__name__.rpartition(".")[0]
    logging.getLogger(engine_package).setLevel(logging.INFO)
    module_logger = logging.getLogger(__name__)
    module_logger.setLevel(logging.INFO)
    module_logger.propagate = False
    if not module_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_LOG_DATEFMT))
        module_logger.addHandler(handler)
    return module_logger


def load_phase1_model_map(path: str | None) -> dict | None:
    """Load and validate the phase-1 model map; ``None`` when no path is given."""
    if path is None:
        return None
    map_path = Path(path)
    if not map_path.is_file():
        raise ValueError(f"Phase-1 model map {path} does not exist or is not a file")
    try:
        text = map_path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Phase-1 model map {path} is not valid UTF-8: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Phase-1 model map {path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Phase-1 model map {path} must be a JSON object")
    result: dict = {}
    for raw_key, value in data.items():
        key_text = str(raw_key)
        if key_text.startswith("_"):
            continue
        if key_text == "default":
            key: int | str = "default"
        else:
            try:
                key = int(key_text)
            except ValueError as exc:
                raise ValueError(
                    f"Phase-1 model map {path} has invalid key {key_text!r}: "
                    "expected 'default', a milestone number or a '_' comment key"
                ) from exc
        if not isinstance(value, str):
            raise ValueError(
                f"Phase-1 model map {path} key {key_text!r} must map to a string model name"
            )
        result[key] = value
    return result


def validate_thread_id(thread_id: str) -> None:
    """Raise ValueError unless ``thread_id`` is a UUID."""
    try:
        uuid.UUID(thread_id)
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError(f"Invalid thread ID '{thread_id}': expected a UUID") from exc


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the CLI arguments; ``None`` reads ``sys.argv[1:]``."""
    parser = argparse.ArgumentParser(
        description="Execute a build's milestones with the Foreman.", allow_abbrev=False
    )
    parser.add_argument(
        "--thread",
        "--thread-id",
        dest="thread",
        required=True,
        help="Thread ID (UUID). --thread-id is an accepted alias.",
    )
    parser.add_argument(
        "--build", dest="build", required=True, help="Bare name of the build under data/."
    )
    parser.add_argument(
        "--container", dest="container", required=False, default=None,
        help="Container name (default: built by the engine).",
    )
    parser.add_argument(
        "--model", dest="model", default=get_default_claude_model(), help="Claude model name."
    )
    parser.add_argument(
        "--phase1-model", dest="phase1_model", default=None, help="Model override for Phase 1."
    )
    parser.add_argument(
        "--phase1-model-map",
        dest="phase1_model_map",
        default=None,
        help="Path to a JSON map of milestone number (or 'default') to Phase-1 model.",
    )
    parser.add_argument(
        "--effort",
        dest="effort",
        default=config_loader.get_default_claude_effort(),
        choices=config_loader.CLAUDE_EFFORT_LEVELS,
        help="Run-wide Claude effort level.",
    )
    parser.add_argument(
        "--phase1-effort",
        dest="phase1_effort",
        default=None,
        choices=config_loader.CLAUDE_EFFORT_LEVELS,
        help="Effort level override for Phase 1.",
    )
    parser.add_argument(
        "--timeout",
        dest="timeout",
        type=int,
        default=get_foreman_timeout(),
        help="Per-invocation timeout in seconds.",
    )
    parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=False,
        help="Print the execution plan without running anything.",
    )
    tokens = sys.argv[1:] if argv is None else argv
    for index, token in enumerate(tokens):
        if token == "--project" or token.startswith("--project="):
            if "=" in token:
                value = token.split("=", 1)[1]
            elif index + 1 < len(tokens):
                value = tokens[index + 1]
            else:
                value = "<value>"
            parser.error(f"--project is not an option; did you mean --build {value}?")
    return parser.parse_args(argv)


async def run_dry_run(thread_id: str, project_name: str, logger: logging.Logger) -> int:
    """Print the execution plan for the build; never runs the engine."""
    project_root = foreman_engine._resolve_project_root()
    project_path = project_root / "data" / project_name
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
    """Run the Foreman engine and return its exit code."""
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
    """Run the CLI; return the exit code. A ValueError from validation propagates."""
    logger = setup_logging()
    args = parse_arguments(argv)
    validate_thread_id(args.thread)
    project_path = foreman_engine._resolve_project_root() / "data" / args.build
    if not project_path.is_dir():
        logger.error(f"Project directory not found: {project_path}")
        return 1
    if not _PROJECT_NAME_RE.match(args.build):
        raise ValueError(f"Invalid project name '{args.build}'")
    phase1_model_map = load_phase1_model_map(args.phase1_model_map)
    if args.dry_run:
        return await run_dry_run(args.thread, args.build, logger)
    return await run_execution(
        thread_id=args.thread,
        project_name=args.build,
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
