"""Operator entry point: run a build's milestones through the Foreman engine."""

import sys
from pathlib import Path

# Both `src` trees, ahead of every `app.*` import: this file also runs bare.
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

# C-013: byte-identical in every CLI that takes a build name.
_PROJECT_NAME_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z")


def setup_logging() -> logging.Logger:
    """Send engine and script records to stderr in one format; return the script logger."""
    # Root stays at ERROR, so third-party libraries stay quiet.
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


def validate_thread_id(thread_id: str) -> None:
    """Raise ValueError unless `thread_id` is a UUID."""
    uuid.UUID(thread_id)


def load_phase1_model_map(path: str | None) -> dict | None:
    """Read the per-milestone Phase 1 model map, or return None when there is none.

    Milestone keys become `int`, `default` is kept, and `_` keys are comments.
    Anything else raises ValueError.
    """
    if path is None:
        return None

    map_path = Path(path)
    if not map_path.is_file():
        raise ValueError(f"Phase 1 model map is not a file: {path}")
    try:
        content = json.loads(map_path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as error:
        raise ValueError(f"Phase 1 model map is not UTF-8: {path}") from error
    except json.JSONDecodeError as error:
        raise ValueError(f"Phase 1 model map is not valid JSON: {path}: {error}") from error
    if not isinstance(content, dict):
        raise ValueError(f"Phase 1 model map must be a JSON object: {path}")

    model_map: dict = {}
    for key, value in content.items():
        if key.startswith("_"):
            continue
        if key == "default":
            normalized = key
        else:
            try:
                normalized = int(key)
            except ValueError:
                raise ValueError(f"Invalid milestone key {key!r} in map {path}") from None
        if not isinstance(value, str):
            raise ValueError(
                f"Model for milestone key {key!r} in map {path} must be a string, got {value!r}"
            )
        model_map[normalized] = value
    return model_map


class _RefuseProjectFlag(argparse.Action):
    """Exit 2 on `--project`, pointing at `--build`."""

    def __call__(self, parser, namespace, values, option_string=None):
        parser.error(f"--project is not a flag; did you mean --build {values}?")


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line; `None` reads `sys.argv[1:]`."""
    parser = argparse.ArgumentParser(
        description="Run a build's unprocessed milestones, in order."
    )
    parser.add_argument(
        "--thread",
        "--thread-id",
        dest="thread",
        required=True,
        help="thread UUID printed by the planner",
    )
    parser.add_argument("--build", required=True, help="name of the build under data/")
    # Registered only to be refused while parsing, in both spellings.
    parser.add_argument(
        "--project",
        action=_RefuseProjectFlag,
        nargs="?",
        const="<name>",
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--container",
        required=False,
        default=None,
        help="container name (default: chosen by the engine)",
    )
    parser.add_argument(
        "--model",
        default=get_default_claude_model(),
        help="Claude model (default: %(default)s)",
    )
    parser.add_argument(
        "--phase1-model",
        dest="phase1_model",
        default=None,
        help="model for Phase 1 (default: --model)",
    )
    parser.add_argument(
        "--phase1-model-map",
        dest="phase1_model_map",
        default=None,
        help="JSON file of Phase 1 models keyed by milestone number",
    )
    parser.add_argument(
        "--effort",
        default=config_loader.get_default_claude_effort(),
        choices=config_loader.CLAUDE_EFFORT_LEVELS,
        help="Claude effort level (default: %(default)s)",
    )
    parser.add_argument(
        "--phase1-effort",
        dest="phase1_effort",
        default=None,
        choices=config_loader.CLAUDE_EFFORT_LEVELS,
        help="effort level for Phase 1 (default: --effort)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=get_foreman_timeout(),
        help="seconds allowed for each Claude invocation (default: %(default)s)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="print the milestones that would run, and run nothing",
    )
    return parser.parse_args(argv)


async def run_dry_run(thread_id: str, project_name: str, logger: logging.Logger) -> int:
    """Print the milestones a run would process; return 0."""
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
    """Hand the run to the engine and return its exit code."""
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
    """Validate the command line, then dry-run or execute; return the exit code."""
    logger = setup_logging()
    args = parse_arguments(argv)
    validate_thread_id(args.thread)

    project_root = foreman_engine._resolve_project_root()
    project_path = project_root / "data" / args.build
    # Existence first, then the name: the order is part of the CLI's behaviour.
    if not project_path.is_dir():
        logger.error(f"Project directory not found: {project_path}")
        return 1
    if not _PROJECT_NAME_RE.match(args.build):
        raise ValueError(f"Invalid project name: {args.build}")

    phase1_model_map = load_phase1_model_map(args.phase1_model_map)

    if args.dry_run:
        return await run_dry_run(args.thread, args.build, logger)
    return await run_execution(
        args.thread,
        args.build,
        args.container,
        args.model,
        args.timeout,
        args.phase1_model,
        phase1_model_map,
        logger,
        effort=args.effort,
        phase1_effort=args.phase1_effort,
    )


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
