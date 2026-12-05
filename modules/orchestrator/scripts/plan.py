"""Planning CLI: turn a strategic directive into milestone specs via the LSE agent."""

import argparse
import asyncio
import os
import re
import sys
import traceback
from pathlib import Path
from typing import Any, Dict

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "src"))

from dotenv import load_dotenv

load_dotenv()

import app.core.persistence as persistence  # noqa: E402
from app.core.state import GraphState  # noqa: E402

PROJECT_NAME_PATTERN = r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"
_PROJECT_NAME_RE = re.compile(PROJECT_NAME_PATTERN)


def _app_root_exists() -> bool:
    return Path("/app").exists()


def _framework_root_env() -> str:
    return os.environ.get("DELTA_FRAMEWORK_ROOT", "")


def _resolve_db_path() -> Path:
    """The shared thread database: ``<root>/data/threads.db`` at every tier."""
    root = _framework_root_env()
    if root:
        return Path(root) / "data" / "threads.db"
    if _app_root_exists():
        return Path("/app/data/threads.db")
    return Path.cwd() / "data" / "threads.db"


def _resolve_project_path() -> Path:
    """The directory holding project directories: ``<root>/data``."""
    root = _framework_root_env()
    if root:
        return Path(root) / "data"
    if _app_root_exists():
        return Path("/app/data")
    return Path.cwd() / "data"


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the CLI arguments (``None`` reads ``sys.argv[1:]``)."""
    parser = argparse.ArgumentParser(description="Plan milestones from a strategic directive.")
    parser.add_argument("--directive", default=None, help="Path to the directive markdown file")
    parser.add_argument("--build", default=None, help="Name of the project build")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Validate inputs and bootstrap the project directory without planning",
    )
    parser.add_argument("--project", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.project is not None:
        suggestion = args.build if args.build is not None else args.project
        parser.error(f"--project is no longer accepted; did you mean --build {suggestion}?")
    missing = [
        flag
        for flag, value in (("--directive", args.directive), ("--build", args.build))
        if value is None
    ]
    if missing:
        parser.error(f"the following arguments are required: {', '.join(missing)}")
    return args


def validate_inputs(directive_path, project_name) -> None:
    """Check the directive file first, then the project name."""
    if not Path(directive_path).is_file():
        raise FileNotFoundError(f"Directive file not found: {directive_path}")
    if not isinstance(project_name, str) or _PROJECT_NAME_RE.match(project_name) is None:
        raise ValueError(f"Invalid project name: {project_name!r}")


def bootstrap_project_directory(project_name) -> Path:
    """Create ``<project>/.ai/milestones`` and return that directory."""
    milestones = (_resolve_project_path() / project_name).absolute() / ".ai" / "milestones"
    milestones.mkdir(parents=True, exist_ok=True)
    return milestones


def load_context(project_name, directive_path) -> Dict[str, Any]:
    """Read the directive as written and resolve the project root."""
    directive = Path(directive_path).read_text(encoding="utf-8")
    return {
        "project_name": project_name,
        "project_root": (_resolve_project_path() / project_name).absolute(),
        "directive": directive,
        "directive_path": str(Path(directive_path).absolute()),
    }


def initialize_graph_state(context, thread) -> GraphState:
    """Assemble the initial state from the context and an already-persisted thread."""
    return {
        "agent_name": "lead_systems_engineer",
        "directive": context.get("directive", ""),
        "project_context": str(context.get("project_root", "")),
        "milestones_content": [],
        "metadata": {
            "thread": thread,
            "directive_path": str(context.get("directive_path", "")),
            "thread_uuid": str(thread.UUID),
        },
    }


async def run_dry_run(directive_path, project_name) -> int:
    """Validate and bootstrap, print the two summary lines, and stop."""
    validate_inputs(directive_path, project_name)
    bootstrap_project_directory(project_name)
    context = load_context(project_name, directive_path)
    print(f"[DRY RUN] Project: {context['project_name']}")
    print(f"[DRY RUN] Directive: {context['directive_path']}")
    return 0


async def run_planning_workflow(directive_path, project_name) -> int:
    """Create a persisted thread and run the LSE agent over the directive."""
    validate_inputs(directive_path, project_name)
    bootstrap_project_directory(project_name)
    context = load_context(project_name, directive_path)

    from app.core.agents.engineering import LSEAgent
    from app.core.llm_factory import log_calls_to_stderr

    log_calls_to_stderr()
    repo = persistence.ThreadRepository(db_path=str(_resolve_db_path().absolute()))
    try:
        thread = await repo.create()
        state = initialize_graph_state(context, thread)
        await LSEAgent().execute(state)
        print(f"Thread: {thread.UUID}")
        return 0
    finally:
        await repo.close()


async def main(argv: list[str] | None = None) -> int:
    """Parse arguments, dispatch to the dry run or the planning run; return the exit code."""
    args = parse_arguments(argv)
    directive_path = args.directive
    try:
        if args.dry_run:
            return await run_dry_run(directive_path, args.build)
        return await run_planning_workflow(directive_path, args.build)
    except ValueError:
        raise
    except FileNotFoundError:
        print(f"Error: Directive file not found: {directive_path}", file=sys.stderr)
        return 1
    except Exception:
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
