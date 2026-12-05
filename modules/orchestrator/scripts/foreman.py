"""Foreman CLI: the sole console-facing wrapper around the Foreman Execution Engine."""

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _p in [str(_HERE.parent / "src"), str(_HERE.parent.parent / "core" / "src")]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

from dotenv import load_dotenv

load_dotenv()

import argparse  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import re  # noqa: E402
import uuid  # noqa: E402

import app.core.config_loader as config_loader  # noqa: E402
import app.orchestrator.foreman as foreman_engine  # noqa: E402
from app.core.config_loader import (  # noqa: E402
    get_default_claude_model,
    get_foreman_timeout,
)

logger = logging.getLogger(__name__)

_LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"

_PROJECT_NAME_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z")


def setup_logging() -> logging.Logger:
    """Configure stderr logging for the engine and this script; return the script logger."""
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


def load_phase1_model_map(path: str | None) -> dict | None:
    """Load the per-milestone Phase 1 model map; fail loud on any malformed input."""
    if path is None:
        return None
    if not Path(path).is_file():
        raise ValueError(f"Phase 1 model map not found or not a file: {path}")
    try:
        text = Path(path).read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Phase 1 model map is not valid UTF-8: {path}: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Phase 1 model map is not valid JSON: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Phase 1 model map top level must be an object: {path}")
    result: dict = {}
    for key, value in data.items():
        key_text = str(key)
        if key_text.startswith("_"):
            continue
        if not isinstance(value, str):
            raise ValueError(
                f"Phase 1 model map value for key {key_text!r} must be a string: {path}"
            )
        if key_text == "default":
            result["default"] = value
            continue
        try:
            number = int(key_text)
        except ValueError as exc:
            raise ValueError(
                f"Phase 1 model map key {key_text!r} is neither 'default', "
                f"an integer milestone number, nor _-prefixed: {path}"
            ) from exc
        result[number] = value
    return result


def validate_thread_id(thread_id: str) -> None:
    """Raise ValueError unless ``thread_id`` parses as a UUID."""
    try:
        uuid.UUID(thread_id)
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError(f"Invalid thread ID (expected a UUID): {thread_id!r}") from exc


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the CLI arguments (``None`` reads ``sys.argv[1:]``)."""
    parser = argparse.ArgumentParser(description="Run the Foreman over a project's milestones.")
    parser.add_argument(
        "--thread",
        "--thread-id",
        dest="thread",
        required=True,
        help="Thread ID (UUID). --thread-id is an accepted alias.",
    )
    parser.add_argument(
        "--build",
        required=True,
        help="Bare project name of the build under data/ (no path separators).",
    )
    parser.add_argument("--container", required=False, default=None, help="Container name")
    parser.add_argument(
        "--model", default=get_default_claude_model(), help="Claude model for the Foreman"
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=get_foreman_timeout(),
        help="Per-invocation timeout in seconds",
    )
    parser.add_argument(
        "--phase1-model", dest="phase1_model", default=None, help="Model for Phase 1"
    )
    parser.add_argument(
        "--phase1-model-map",
        dest="phase1_model_map",
        default=None,
        help="Path to a JSON file mapping milestone numbers to Phase 1 models",
    )
    parser.add_argument(
        "--effort",
        default=config_loader.get_default_claude_effort(),
        choices=config_loader.CLAUDE_EFFORT_LEVELS,
        help="Reasoning effort level",
    )
    parser.add_argument(
        "--phase1-effort",
        dest="phase1_effort",
        default=None,
        choices=config_loader.CLAUDE_EFFORT_LEVELS,
        help="Reasoning effort level for Phase 1",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Print the execution plan without running",
    )

    # Legacy refusal runs before the required-argument check, so `--project demo`
    # alone reports the hint rather than a missing `--build`.
    legacy = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    legacy.add_argument("--project", default=None)
    legacy.add_argument("--build", default=None)
    known, _ = legacy.parse_known_args(argv)
    if known.project is not None:
        suggestion = known.build if known.build is not None else known.project
        parser.error(f"--project is no longer accepted; did you mean --build {suggestion}?")

    return parser.parse_args(argv)


async def run_dry_run(thread_id: str, project_name: str, logger: logging.Logger) -> int:
    """Print the milestones that remain to run; awaits nothing."""
    project_root = foreman_engine._resolve_project_root()
    project_path = project_root / "data" / project_name
    milestones_dir = project_path / ".ai" / "milestones"
    logger.info(f"Dry run for thread {thread_id} against {project_path}")
    milestones = foreman_engine.discover_milestones(milestones_dir, project_path=project_path)
    print(f"Execution plan for project '{project_name}':")
    for number, path in milestones:
        print(f"  {number}. {path.name}")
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
    """Dispatch to the engine and return its exit code."""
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
    """Parse, validate, and dispatch to the dry run or the full execution."""
    logger = setup_logging()
    args = parse_arguments(argv)
    validate_thread_id(args.thread)

    project_root = foreman_engine._resolve_project_root()
    project_path = project_root / "data" / args.build
    if not project_path.is_dir():
        logger.error(f"Project directory not found: {project_path}")
        return 1

    if not _PROJECT_NAME_RE.match(args.build):
        raise ValueError(f"Invalid project name: '{args.build}'")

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
    import asyncio

    sys.exit(asyncio.run(main()))
