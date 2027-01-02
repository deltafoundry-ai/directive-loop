"""Plan the milestones of one directive for a named build."""

import argparse
import asyncio
import os
import re
import sys
import traceback
from pathlib import Path
from typing import Any, Dict

# Unconditional: a guard would let another tree's src, already on the path, win.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "src"))

from dotenv import load_dotenv

import app.core.persistence as persistence
from app.core.state import GraphState

load_dotenv()

_PROJECT_NAME_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z")


def _app_root_exists() -> bool:
    """Say whether the container root ``/app`` is present."""
    return Path("/app").exists()


def _resolve_db_path() -> Path:
    """Return the framework's thread database, ``<root>/data/threads.db``."""
    root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if root:
        return Path(root) / "data" / "threads.db"
    if _app_root_exists():
        return Path("/app/data/threads.db")
    return Path.cwd() / "data" / "threads.db"


def _resolve_project_path() -> Path:
    """Return the ``<root>/data`` directory that holds the projects."""
    root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if root:
        return Path(root) / "data"
    if _app_root_exists():
        return Path("/app/data")
    return Path.cwd() / "data"


def _refuse_project(value: str) -> str:
    """Reject ``--project`` while parsing, before required flags are checked."""
    raise argparse.ArgumentTypeError(f"did you mean --build {value}?")


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse ``argv``, or ``sys.argv[1:]`` when it is ``None``."""
    parser = argparse.ArgumentParser(
        description="Plan the milestones of a strategic directive."
    )
    parser.add_argument("--directive", required=True, help="Directive file to plan.")
    parser.add_argument("--build", required=True, help="Name of the build under data/.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check the inputs and stop before any planning.",
    )
    parser.add_argument("--project", type=_refuse_project, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def validate_inputs(directive_path: str, project_name: str) -> None:
    """Check the directive file first, then the project name.

    Raises:
        FileNotFoundError: ``directive_path`` is not a file.
        ValueError: ``project_name`` is not a safe bare name.
    """
    if not Path(directive_path).is_file():
        raise FileNotFoundError(f"Directive file not found: {directive_path}")
    if not project_name or not _PROJECT_NAME_RE.match(project_name):
        raise ValueError(
            f"Invalid project name {project_name!r}: use letters, digits, '.', '_' "
            "and '-', with no leading dot and no '..'."
        )


def bootstrap_project_directory(project_name: str) -> Path:
    """Create the project's milestones directory if needed and return it."""
    milestones = (
        (_resolve_project_path() / project_name).absolute() / ".ai" / "milestones"
    )
    milestones.mkdir(parents=True, exist_ok=True)
    return milestones


def load_context(project_name: str, directive_path: str) -> Dict[str, Any]:
    """Read the directive and gather what the initial state needs."""
    return {
        "project_name": project_name,
        "project_root": (_resolve_project_path() / project_name).absolute(),
        "directive": Path(directive_path).read_text(encoding="utf-8"),
        "directive_path": str(Path(directive_path).absolute()),
    }


def initialize_graph_state(
    context: Dict[str, Any], thread: persistence.Thread
) -> GraphState:
    """Build the initial state around the already persisted ``thread``."""
    return {
        "agent_name": "lead_systems_engineer",
        "directive": context.get("directive", ""),
        "project_context": str(context.get("project_root", "")),
        "milestones_content": [],
        "metadata": {
            "thread": thread,
            "directive_path": str(context.get("directive_path", "")),
            # Case is kept: threads.uuid is a case-sensitive key.
            "thread_uuid": str(thread.UUID),
        },
    }


async def run_dry_run(directive_path, project_name) -> int:
    """Validate, create the milestones directory and report what would be planned."""
    validate_inputs(directive_path, project_name)
    bootstrap_project_directory(project_name)
    context = load_context(project_name, directive_path)
    print(f"[DRY RUN] Project: {context['project_name']}")
    print(f"[DRY RUN] Directive: {context['directive_path']}")
    return 0


async def run_planning_workflow(directive_path, project_name) -> int:
    """Persist a thread and have the LSE agent plan the directive under it."""
    validate_inputs(directive_path, project_name)
    bootstrap_project_directory(project_name)
    context = load_context(project_name, directive_path)

    # Looked up at call time, so a patch at the definition site is seen.
    from app.core.agents.engineering import LSEAgent
    from app.core.llm_factory import log_calls_to_stderr

    log_calls_to_stderr()
    db_path = _resolve_db_path().absolute()
    # Outside the try: if this raises, there is nothing to close.
    repo = persistence.ThreadRepository(db_path=str(db_path))
    try:
        thread = await repo.create()
        state = initialize_graph_state(context, thread)
        await LSEAgent().execute(state)
        print(f"Thread: {str(thread.UUID)}")
        return 0
    finally:
        await repo.close()


async def main(argv: list[str] | None = None) -> int:
    """Run the dry run or the planning workflow.

    Returns:
        ``0`` on success, ``1`` on a missing file or an unexpected error.

    Raises:
        SystemExit: The arguments are unusable (``argparse``, code ``2``).
        ValueError: Left uncaught so that its traceback is shown.
    """
    args = parse_arguments(argv)
    run = run_dry_run if args.dry_run else run_planning_workflow
    try:
        return await run(args.directive, args.build)
    except ValueError:
        raise
    except FileNotFoundError:
        print(f"Error: Directive file not found: {args.directive}", file=sys.stderr)
        return 1
    except Exception:
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
