"""Operator CLI: run the Foreman over a target build's milestone specs."""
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

import app.orchestrator.foreman as foreman_engine  # noqa: E402
import app.core.config_loader as config_loader  # noqa: E402
from app.core.config_loader import get_default_claude_model, get_foreman_timeout  # noqa: E402

logger = logging.getLogger(__name__)

_LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
_LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"
_PROJECT_NAME_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z")


def setup_logging() -> logging.Logger:
    """Configure the engine package logger, root, and this script's logger."""
    engine_package = foreman_engine.__name__.rpartition(".")[0]
    logging.getLogger(engine_package).setLevel(logging.INFO)
    logging.basicConfig(level=logging.ERROR, format=_LOG_FORMAT, datefmt=_LOG_DATEFMT)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt=_LOG_DATEFMT))
        logger.addHandler(handler)
    return logger


def validate_thread_id(thread_id: str) -> None:
    try:
        uuid.UUID(thread_id)
    except (ValueError, AttributeError, TypeError):
        raise ValueError(f"Invalid thread UUID: {thread_id}")


def load_phase1_model_map(path: str | None) -> dict | None:
    if path is None:
        return None
    p = Path(path)
    if not p.exists() or p.is_dir():
        raise ValueError(f"Phase 1 model map file not found or is a directory: {path}")
    try:
        text = p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"Phase 1 model map file is not valid UTF-8: {path}")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        raise ValueError(f"Phase 1 model map must be a JSON object: {path}")
    if not isinstance(data, dict):
        raise ValueError(f"Phase 1 model map must be a JSON object: {path}")
    mapping: dict = {}
    for key, value in data.items():
        if isinstance(key, str) and key.startswith("_"):
            continue
        if key == "default":
            if not isinstance(value, str):
                raise ValueError(f"Invalid model name for key {key} in {path}")
            mapping["default"] = value
            continue
        try:
            norm_key = int(key)
        except ValueError:
            raise ValueError(f"Invalid milestone key '{key}' in {path}")
        if not isinstance(value, str):
            raise ValueError(f"Invalid model name for key {key} in {path}")
        mapping[norm_key] = value
    return mapping


class _RejectProjectAction(argparse.Action):
    """Refuse the legacy --project flag at parse time, pointing at --build."""

    def __call__(self, parser, namespace, values, option_string=None):
        parser.error(f"unrecognized option {option_string}; did you mean --build {values}?")


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the Foreman over a target build's milestone specifications."
    )
    parser.add_argument(
        "--thread", "--thread-id", dest="thread", required=True,
        help="Thread ID (UUID). --thread-id is an accepted alias.",
    )
    parser.add_argument("--build", required=True, help="Target build name (bare project name)")
    parser.add_argument(
        "--project", action=_RejectProjectAction, dest="_legacy_project",
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--container", default=None, required=False, help="Target container name")
    parser.add_argument("--model", default=get_default_claude_model(), help="Claude model name")
    parser.add_argument(
        "--phase1-model", dest="phase1_model", default=None, help="Phase 1 Claude model override"
    )
    parser.add_argument(
        "--phase1-model-map", dest="phase1_model_map", default=None,
        help="Path to JSON milestone model routing map",
    )
    parser.add_argument(
        "--effort", default=config_loader.get_default_claude_effort(),
        choices=config_loader.CLAUDE_EFFORT_LEVELS, help="Claude effort level",
    )
    parser.add_argument(
        "--phase1-effort", dest="phase1_effort", default=None,
        choices=config_loader.CLAUDE_EFFORT_LEVELS, help="Phase 1 Claude effort level override",
    )
    parser.add_argument(
        "--timeout", type=int, default=get_foreman_timeout(),
        help="Execution timeout in seconds",
    )
    parser.add_argument(
        "--dry-run", action="store_true", default=False,
        help="Preview milestone execution plan without running",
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
    model: str | None,
    timeout: int | None,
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
    logger = setup_logging()
    args = parse_arguments(argv)
    validate_thread_id(args.thread)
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
