"""Run, or preview, the Foreman for one build: the only command line of the engine."""

import argparse
import asyncio
import json
import logging
import re
import sys
import uuid
from pathlib import Path

# A bare-file run finds neither source tree without these.
_HERE = Path(__file__).resolve().parent
for _source in (
    str(_HERE.parent / "src"),
    str(_HERE.parent.parent / "core" / "src"),
):
    if _source not in sys.path:
        sys.path.insert(0, _source)

from dotenv import load_dotenv

load_dotenv()

import app.core.config_loader as config_loader
import app.orchestrator.foreman as foreman_engine

logger = logging.getLogger(__name__)

_LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"
_PROJECT_NAME_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z")


def setup_logging() -> logging.Logger:
    """Send this script's and the engine's records to stderr in one format.

    Returns:
        This script's logger.
    """
    # Root stays at ERROR so that third-party libraries stay quiet.
    logging.basicConfig(level=logging.ERROR, format=_LOG_FORMAT, datefmt=_LOG_DATEFMT)
    # The engine's logger would otherwise inherit ERROR and say nothing.
    engine_package = foreman_engine.__name__.rpartition(".")[0]
    logging.getLogger(engine_package).setLevel(logging.INFO)

    module_logger = logger
    module_logger.setLevel(logging.INFO)
    module_logger.propagate = False
    if not module_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_LOG_DATEFMT))
        module_logger.addHandler(handler)
    return module_logger


def validate_thread_id(thread_id: str) -> None:
    """Check that ``thread_id`` is a UUID.

    Raises:
        ValueError: It is not.
    """
    uuid.UUID(thread_id)


def load_phase1_model_map(path: str | None) -> dict | None:
    """Read the per-milestone Phase 1 model map from a JSON file.

    Keys become milestone numbers, ``"default"`` aside. Keys that start with
    ``_`` are comments and are dropped.

    Returns:
        The map, or ``None`` when ``path`` is ``None``.

    Raises:
        ValueError: The file is missing or unreadable, is not a JSON object, or
            holds a key that is not a number or a value that is not a string.
    """
    if path is None:
        return None
    try:
        map_path = Path(path)
        if not map_path.is_file():
            raise ValueError(f"Phase 1 model map is not a file: {path}")
        raw = json.loads(map_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, OSError, json.JSONDecodeError) as error:
        raise ValueError(f"Cannot read Phase 1 model map {path}: {error}") from error
    if not isinstance(raw, dict):
        raise ValueError(f"Phase 1 model map must be a JSON object: {path}")

    model_map: dict = {}
    for key, value in raw.items():
        key_text = str(key)
        if key_text.startswith("_"):
            continue
        if key_text == "default":
            map_key = key_text
        else:
            try:
                map_key = int(key_text)
            except ValueError as error:
                raise ValueError(
                    f"Invalid key {key_text!r} in Phase 1 model map {path}: expected "
                    "a milestone number or 'default'"
                ) from error
        if not isinstance(value, str):
            raise ValueError(
                f"Value of key {key_text!r} in Phase 1 model map {path} must be a "
                "string"
            )
        model_map[map_key] = value
    return model_map


def _refuse_project(value: str) -> str:
    """Reject ``--project`` while parsing, before anything else is checked."""
    raise argparse.ArgumentTypeError(f"did you mean --build {value}?")


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse ``argv``, or ``sys.argv[1:]`` when it is ``None``."""
    parser = argparse.ArgumentParser(
        description="Execute the unprocessed milestones of a build."
    )
    parser.add_argument(
        "--thread",
        "--thread-id",
        dest="thread",
        required=True,
        help="Thread ID (UUID). --thread-id is an accepted alias.",
    )
    parser.add_argument("--build", required=True, help="Name of the build under data/.")
    parser.add_argument(
        "--container",
        default=None,
        help="Container of the build; the Foreman names it when omitted.",
    )
    parser.add_argument(
        "--model",
        default=config_loader.get_default_claude_model(),
        help="Claude model for the run (default: %(default)s).",
    )
    parser.add_argument(
        "--phase1-model",
        dest="phase1_model",
        default=None,
        help="Claude model for Phase 1 only.",
    )
    parser.add_argument(
        "--phase1-model-map",
        dest="phase1_model_map",
        default=None,
        help="JSON file that maps milestone numbers to Phase 1 models.",
    )
    parser.add_argument(
        "--effort",
        default=config_loader.get_default_claude_effort(),
        choices=config_loader.CLAUDE_EFFORT_LEVELS,
        help="Effort for the run (default: %(default)s).",
    )
    parser.add_argument(
        "--phase1-effort",
        dest="phase1_effort",
        default=None,
        choices=config_loader.CLAUDE_EFFORT_LEVELS,
        help="Effort for Phase 1 only.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=config_loader.get_foreman_timeout(),
        help="Seconds allowed for each Claude call (default: %(default)s).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the milestones that would run and stop.",
    )
    parser.add_argument("--project", type=_refuse_project, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


async def run_dry_run(thread_id: str, project_name: str, logger: logging.Logger) -> int:
    """Print the milestones a run would execute, without executing any."""
    project_path = foreman_engine._resolve_project_root() / "data" / project_name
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
    model: str | None,
    timeout: int | None,
    phase1_model: str | None,
    phase1_model_map: dict | None,
    logger: logging.Logger,
    *,
    effort: str | None = None,
    phase1_effort: str | None = None,
) -> int:
    """Run the Foreman and return its exit code."""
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
    """Check the arguments, then preview or run the build.

    Returns:
        The Foreman's exit code, ``0`` for a dry run, or ``1`` when the build
        has no directory.

    Raises:
        SystemExit: The arguments are unusable (``argparse``, code ``2``).
        ValueError: The thread ID, the build name or the model map is invalid.
    """
    setup_logging()
    args = parse_arguments(argv)
    validate_thread_id(args.thread)

    project_path = foreman_engine._resolve_project_root() / "data" / args.build
    # Before the name check: a name that is no directory is reported as missing.
    if not project_path.is_dir():
        logger.error(f"Project directory not found: {project_path}")
        return 1
    if not _PROJECT_NAME_RE.match(args.build):
        raise ValueError(
            f"Invalid project name {args.build!r}: use letters, digits, '.', '_' "
            "and '-', with no leading dot and no '..'."
        )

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
