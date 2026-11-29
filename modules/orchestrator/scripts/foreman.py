"""Operator CLI: run a planned build's milestones through the Foreman execution engine.

Usage:
    python modules/orchestrator/scripts/foreman.py --thread <uuid> --build <name>
        [--container <name>] [--model <model>] [--phase1-model <model>]
        [--phase1-model-map <path>] [--effort <level>] [--phase1-effort <level>]
        [--timeout <seconds>] [--dry-run]

This script is the sole CLI surface of the Foreman; the engine
(``app.orchestrator.foreman``) is library-only.
"""
from pathlib import Path
import sys

_HERE = Path(__file__).resolve().parent
for _p in [str(_HERE.parent / "src"), str(_HERE.parent.parent / "core" / "src")]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

import argparse  # noqa: E402
import asyncio  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import re  # noqa: E402
import uuid  # noqa: E402

import app.core.config_loader as config_loader  # noqa: E402
import app.orchestrator.foreman as foreman_engine  # noqa: E402

logger = logging.getLogger(__name__)

_LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"
_PROJECT_NAME_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z")


def setup_logging() -> logging.Logger:
    """Configure stderr logging for the CLI run and return the module-scope ``logger``.

    Root stays at ``ERROR`` (third-party libraries stay quiet); the engine's package logger is
    raised to ``INFO`` so its records reach root's handler. Both handlers share one format and
    one stream (stderr).
    """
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
    """Load a per-milestone Phase-1 model map from a JSON file; ``None`` returns ``None``.

    Keys are milestone numbers (coerced with ``int()``), ``"default"`` (kept verbatim), or
    ``_``-prefixed comments (skipped). Every failure is a ``ValueError`` naming the file.
    """
    if path is None:
        return None

    map_path = Path(path)
    if not map_path.exists():
        raise ValueError(f"Phase-1 model map not found: {path}")
    if not map_path.is_file():
        raise ValueError(f"Phase-1 model map is not a regular file: {path}")

    try:
        text = map_path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Phase-1 model map is not valid UTF-8: {path} ({exc})") from exc

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Phase-1 model map is not valid JSON: {path} ({exc})") from exc

    if not isinstance(data, dict):
        raise ValueError(
            f"Phase-1 model map must be a JSON object, got {type(data).__name__}: {path}"
        )

    result: dict = {}
    for key_text, value in data.items():
        if key_text.startswith("_"):
            continue
        if not isinstance(value, str):
            raise ValueError(
                f"Phase-1 model map value for key {key_text!r} must be a string, "
                f"got {type(value).__name__}: {path}"
            )
        if key_text == "default":
            result["default"] = value
            continue
        try:
            milestone_number = int(key_text)
        except ValueError:
            raise ValueError(
                f"Phase-1 model map key {key_text!r} is not a milestone number, "
                f"'default' or a '_' comment: {path}"
            ) from None
        result[milestone_number] = value
    return result


def validate_thread_id(thread_id: str) -> None:
    """Raise ``ValueError`` unless ``thread_id`` is a UUID."""
    try:
        uuid.UUID(thread_id)
    except (ValueError, TypeError, AttributeError):
        raise ValueError(f"Invalid thread ID (expected a UUID): {thread_id}") from None


class _RefuseProject(argparse.Action):
    """Refuse the retired ``--project`` flag at parse time, pointing at ``--build``."""

    def __call__(self, parser, namespace, values, option_string=None) -> None:
        name = values if values else "<name>"
        parser.error(f"argument --project is no longer accepted; did you mean --build {name}?")


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the Foreman CLI flags; ``argv=None`` reads ``sys.argv[1:]``."""
    parser = argparse.ArgumentParser(
        description="Execute a planned build's milestones with the Foreman engine."
    )
    parser.add_argument(
        "--thread",
        "--thread-id",
        dest="thread",
        type=str,
        required=True,
        help="Thread ID (UUID). --thread-id is an accepted alias.",
    )
    parser.add_argument("--build", type=str, required=True, help="Build / project name.")
    parser.add_argument("--project", nargs="?", action=_RefuseProject, help=argparse.SUPPRESS)
    parser.add_argument(
        "--container",
        type=str,
        required=False,
        default=None,
        help="Target container name (default: chosen by the engine).",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=config_loader.get_default_claude_model(),
        help="Claude model for every phase (default: workflow config claude_model).",
    )
    parser.add_argument(
        "--phase1-model",
        dest="phase1_model",
        type=str,
        default=None,
        help="Claude model override for Phase 1 only.",
    )
    parser.add_argument(
        "--phase1-model-map",
        dest="phase1_model_map",
        type=str,
        default=None,
        help="Path to a JSON map of milestone number (or 'default') to Phase-1 model.",
    )
    parser.add_argument(
        "--effort",
        type=str,
        default=config_loader.get_default_claude_effort(),
        choices=config_loader.CLAUDE_EFFORT_LEVELS,
        help="Claude reasoning effort (default: workflow config claude_effort).",
    )
    parser.add_argument(
        "--phase1-effort",
        dest="phase1_effort",
        type=str,
        default=None,
        choices=config_loader.CLAUDE_EFFORT_LEVELS,
        help="Claude reasoning effort override for Phase 1 only.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=config_loader.get_foreman_timeout(),
        help="Per-phase timeout in seconds (default: workflow config foreman_timeout).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Print the execution plan without running any milestone.",
    )
    return parser.parse_args(argv)


async def run_dry_run(thread_id: str, project_name: str, logger: logging.Logger) -> int:
    """Print the milestones the engine would run for ``project_name``, then return ``0``."""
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
    """Delegate the run to the engine's ``run_foreman`` and return its exit code."""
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
    log = setup_logging()
    args = parse_arguments(argv)
    validate_thread_id(args.thread)

    project_path = foreman_engine._resolve_project_root() / "data" / args.build
    if not project_path.is_dir():
        log.error(f"Project directory not found: {project_path}")
        return 1
    if not _PROJECT_NAME_RE.match(args.build):
        raise ValueError(f"Invalid project name: {args.build}")

    model_map = load_phase1_model_map(args.phase1_model_map)

    if args.dry_run:
        return await run_dry_run(args.thread, args.build, log)
    return await run_execution(
        args.thread,
        args.build,
        args.container,
        args.model,
        args.timeout,
        args.phase1_model,
        model_map,
        log,
        effort=args.effort,
        phase1_effort=args.phase1_effort,
    )


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
