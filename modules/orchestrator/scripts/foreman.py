"""Foreman CLI: the sole command-line surface of the Foreman execution engine (§4.9)."""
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

import app.orchestrator.foreman as foreman_engine
import app.core.config_loader as config_loader

logger = logging.getLogger(__name__)

_LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"

_PROJECT_NAME_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z")


def setup_logging() -> logging.Logger:
    """Configure two-tier logging: quiet root, INFO engine package, one stderr handler."""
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
    """Load a Phase 1 model map JSON file; keys become ints, "default" is kept."""
    if path is None:
        return None
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"Phase 1 model map file not found or is not a file: {path}")
    try:
        text = p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"Invalid UTF-8 in model map file: {path}")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in model map file {path}: {exc}")
    if not isinstance(data, dict):
        raise ValueError(f"Model map must be a JSON object: {path}")
    result: dict = {}
    for key, val in data.items():
        if str(key).startswith("_"):
            continue
        if not isinstance(val, str):
            raise ValueError(f"Model map value for key '{key}' must be a string in {path}")
        if str(key) == "default":
            result["default"] = val
            continue
        try:
            result[int(str(key))] = val
        except ValueError:
            raise ValueError(
                f"Invalid milestone key '{key}' in {path}: must be an integer, 'default', or start with '_'"
            )
    return result


def validate_thread_id(thread_id: str) -> None:
    try:
        uuid.UUID(thread_id)
    except (ValueError, AttributeError, TypeError):
        raise ValueError(f"Invalid thread UUID: {thread_id}")


class _RefuseProjectAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        parser.error(f"unrecognized option {option_string}; did you mean --build {values}?")


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Foreman Execution Engine CLI")
    parser.add_argument(
        "--project", action=_RefuseProjectAction, help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--build", dest="build", required=True, help="Bare project/build name under data/"
    )
    parser.add_argument(
        "--thread", "--thread-id", dest="thread", required=True,
        help="Thread ID (UUID). --thread-id is an accepted alias.",
    )
    parser.add_argument(
        "--container", dest="container", required=False, default=None,
        help="Target container name",
    )
    parser.add_argument(
        "--model", dest="model", default=config_loader.get_default_claude_model(),
        help="Claude model for the milestone phases",
    )
    parser.add_argument(
        "--timeout", dest="timeout", type=int, default=config_loader.get_foreman_timeout(),
        help="Per-phase timeout in seconds",
    )
    parser.add_argument(
        "--effort", dest="effort", default=config_loader.get_default_claude_effort(),
        choices=config_loader.CLAUDE_EFFORT_LEVELS,
        help="Claude reasoning effort level",
    )
    parser.add_argument(
        "--phase1-model", dest="phase1_model", default=None,
        help="Override the model for Phase 1",
    )
    parser.add_argument(
        "--phase1-model-map", dest="phase1_model_map", default=None,
        help="Path to a JSON file mapping milestone numbers to Phase 1 models",
    )
    parser.add_argument(
        "--phase1-effort", dest="phase1_effort", default=None,
        choices=config_loader.CLAUDE_EFFORT_LEVELS,
        help="Override the effort level for Phase 1",
    )
    parser.add_argument(
        "--dry-run", dest="dry_run", action="store_true", default=False,
        help="Preview execution plan without running",
    )
    return parser.parse_args(argv)


async def run_dry_run(thread_id: str, project_name: str, logger: logging.Logger) -> int:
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
    cli_logger = setup_logging()
    args = parse_arguments(argv)
    validate_thread_id(args.thread)
    project_path = foreman_engine._resolve_project_root() / "data" / args.build
    if not project_path.is_dir():
        cli_logger.error(f"Project directory not found: {project_path}")
        return 1
    if not _PROJECT_NAME_RE.match(args.build):
        raise ValueError(f"Invalid project name: {args.build}")
    model_map = load_phase1_model_map(args.phase1_model_map)
    if args.dry_run:
        return await run_dry_run(thread_id=args.thread, project_name=args.build, logger=cli_logger)
    return await run_execution(
        thread_id=args.thread,
        project_name=args.build,
        container_name=args.container,
        model=args.model,
        timeout=args.timeout,
        phase1_model=args.phase1_model,
        phase1_model_map=model_map,
        logger=cli_logger,
        effort=args.effort,
        phase1_effort=args.phase1_effort,
    )


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
