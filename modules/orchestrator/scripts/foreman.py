"""Foreman CLI: run a build's pending milestones through the execution engine.

Usage::

    python modules/orchestrator/scripts/foreman.py --thread <uuid> --build <name>
        [--dry-run]

The engine, ``app.orchestrator.foreman``, is a library; this is its command line.
"""
import argparse
import asyncio
import json
import logging
import re
import sys
import uuid
from pathlib import Path

from dotenv import load_dotenv

_HERE = Path(__file__).resolve().parent
for _p in [str(_HERE.parent / "src"), str(_HERE.parent.parent / "core" / "src")]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

load_dotenv()

import app.core.config_loader as config_loader  # noqa: E402
import app.orchestrator.foreman as foreman_engine  # noqa: E402
from app.core.config_loader import (  # noqa: E402
    get_default_claude_model,
    get_foreman_timeout,
)

_PROJECT_NAME_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z")
_LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"

logger = logging.getLogger(__name__)


def setup_logging() -> logging.Logger:
    """Send engine and CLI records to stderr in one format; return our logger.

    Root stays at ERROR so that third-party loggers are quiet. The engine's
    package is raised to INFO, and its records reach root's handler.
    """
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
    """Return the milestone-number to model map in the JSON file at ``path``.

    Keys become ``int`` except ``"default"``; keys starting with ``_`` are
    comments. ``None`` returns ``None``. Raises ``ValueError`` naming the path.
    """
    if path is None:
        return None
    if not Path(path).is_file():
        raise ValueError(f"Phase 1 model map is not a file: {path}")
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except UnicodeDecodeError as exc:
        raise ValueError(f"Phase 1 model map is not valid UTF-8: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Phase 1 model map is not valid JSON: {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Phase 1 model map must be a JSON object: {path}")

    model_map = {}
    for key, value in data.items():
        key_text = str(key)
        if key_text.startswith("_"):
            continue
        if not isinstance(value, str):
            raise ValueError(
                f"Phase 1 model map value for key {key_text!r} must be a string: {path}"
            )
        if key_text == "default":
            model_map[key_text] = value
            continue
        try:
            number = int(key_text)
        except ValueError as exc:
            raise ValueError(
                f"Invalid Phase 1 model map key {key_text!r}: {path}"
            ) from exc
        model_map[number] = value
    return model_map


def validate_thread_id(thread_id: str) -> None:
    """Raise ``ValueError`` unless ``thread_id`` is a UUID."""
    uuid.UUID(thread_id)


class _RefuseProject(argparse.Action):
    """Refuse ``--project`` as soon as it is read, pointing at ``--build``."""

    def __call__(self, parser, namespace, values, option_string=None):
        parser.error(f"--project is not supported; did you mean --build {values}?")


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line; ``None`` reads ``sys.argv[1:]``."""
    parser = argparse.ArgumentParser(description="Run a build's pending milestones.")
    parser.add_argument(
        "--thread",
        "--thread-id",
        dest="thread",
        required=True,
        help="thread UUID of the run",
    )
    parser.add_argument(
        "--build", dest="build", required=True, help="build (project) name"
    )
    parser.add_argument(
        "--container",
        dest="container",
        default=None,
        help="container name (the engine derives one when omitted)",
    )
    parser.add_argument(
        "--model",
        dest="model",
        default=get_default_claude_model(),
        help="Claude model (default: %(default)s)",
    )
    parser.add_argument(
        "--timeout",
        dest="timeout",
        type=int,
        default=get_foreman_timeout(),
        help="seconds allowed for each Claude invocation (default: %(default)s)",
    )
    parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=False,
        help="print the pending milestones without running them",
    )
    parser.add_argument(
        "--phase1-model",
        dest="phase1_model",
        default=None,
        help="Claude model for Phase 1",
    )
    parser.add_argument(
        "--phase1-model-map",
        dest="phase1_model_map",
        default=None,
        help="JSON file mapping milestone numbers to Phase 1 models",
    )
    parser.add_argument(
        "--effort",
        dest="effort",
        default=config_loader.get_default_claude_effort(),
        choices=config_loader.CLAUDE_EFFORT_LEVELS,
        help="Claude effort level (default: %(default)s)",
    )
    parser.add_argument(
        "--phase1-effort",
        dest="phase1_effort",
        default=None,
        choices=config_loader.CLAUDE_EFFORT_LEVELS,
        help="Claude effort level for Phase 1",
    )
    parser.add_argument(
        "--project",
        action=_RefuseProject,
        nargs="?",
        const="<value>",
        help=argparse.SUPPRESS,
    )
    return parser.parse_args(argv)


async def run_dry_run(thread_id: str, project_name: str, logger: logging.Logger) -> int:
    """Print the milestones a run would execute, without executing them."""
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
    model: str | None,
    timeout: int | None,
    phase1_model: str | None,
    phase1_model_map: dict | None,
    logger: logging.Logger,
    *,
    effort: str | None = None,
    phase1_effort: str | None = None,
) -> int:
    """Run the engine and return its exit code.

    ``container_name`` is passed on as given; the engine owns its default.
    """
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
    """Run the CLI and return its exit code. A ``ValueError`` propagates."""
    logger = setup_logging()
    args = parse_arguments(argv)
    validate_thread_id(args.thread)

    # Existence is checked before the name: a missing target exits 1.
    project_path = foreman_engine._resolve_project_root() / "data" / args.build
    if not project_path.is_dir():
        logger.error(f"Project directory not found: {project_path}")
        return 1
    if not _PROJECT_NAME_RE.match(args.build):
        raise ValueError(f"Invalid project name: {args.build}")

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
