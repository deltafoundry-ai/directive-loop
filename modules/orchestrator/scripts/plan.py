"""Plan CLI: synthesize milestone files for a project from a directive.

Usage::

    python modules/orchestrator/scripts/plan.py --directive <file> --build <name>
        [--dry-run]
"""
import argparse
import asyncio
import os
import re
import sys
import traceback
from pathlib import Path
from typing import Dict

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "src"))

load_dotenv()

import app.core.persistence as persistence  # noqa: E402
from app.core.state import GraphState  # noqa: E402

_PROJECT_NAME_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z")


def _app_root_exists() -> bool:
    """Return whether the container's ``/app`` root is present."""
    return Path("/app").exists()


def _resolve_db_path() -> Path:
    """Return the thread database: ``threads.db`` in the framework's ``data``."""
    root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if root:
        return Path(root) / "data" / "threads.db"
    if _app_root_exists():
        return Path("/app/data/threads.db")
    return Path.cwd() / "data" / "threads.db"


def _resolve_project_path() -> Path:
    """Return the ``data`` directory that holds the projects."""
    root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if root:
        return Path(root) / "data"
    if _app_root_exists():
        return Path("/app/data")
    return Path.cwd() / "data"


class _RefuseProject(argparse.Action):
    """Refuse ``--project`` as soon as it is read, pointing at ``--build``."""

    def __call__(self, parser, namespace, values, option_string=None):
        parser.error(f"--project is not supported; did you mean --build {values}?")


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line; ``None`` reads ``sys.argv[1:]``."""
    parser = argparse.ArgumentParser(description="Plan milestones from a directive.")
    parser.add_argument("--directive", required=True, help="path to the directive file")
    parser.add_argument("--build", required=True, help="build (project) name")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and create the project directories without planning",
    )
    parser.add_argument(
        "--project",
        action=_RefuseProject,
        nargs="?",
        const="<value>",
        help=argparse.SUPPRESS,
    )
    return parser.parse_args(argv)


def validate_inputs(directive_path: str, project_name: str) -> None:
    """Check the directive file first, then the project name.

    Raises ``FileNotFoundError`` or ``ValueError``.
    """
    if not Path(directive_path).is_file():
        raise FileNotFoundError(f"Directive file not found: {directive_path}")
    if not _PROJECT_NAME_RE.match(project_name):
        raise ValueError(f"Invalid project name: {project_name!r}")


def bootstrap_project_directory(project_name: str) -> Path:
    """Create the project's milestones directory, if needed, and return it."""
    project_root = (_resolve_project_path() / project_name).absolute()
    milestones = project_root / ".ai" / "milestones"
    milestones.mkdir(parents=True, exist_ok=True)
    return milestones


def load_context(project_name: str, directive_path: str) -> Dict:
    """Read the directive verbatim and gather the planning context."""
    return {
        "project_name": project_name,
        "project_root": (_resolve_project_path() / project_name).absolute(),
        "directive": Path(directive_path).read_text(encoding="utf-8"),
        "directive_path": str(Path(directive_path).absolute()),
    }


def initialize_graph_state(context: Dict, thread: persistence.Thread) -> GraphState:
    """Build the initial graph state for a persisted ``thread``."""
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
    """Validate the inputs and create the directories, without planning."""
    validate_inputs(directive_path, project_name)
    bootstrap_project_directory(project_name)
    context = load_context(project_name, directive_path)
    print(f"[DRY RUN] Project: {context['project_name']}")
    print(f"[DRY RUN] Directive: {context['directive_path']}")
    return 0


async def run_planning_workflow(directive_path, project_name) -> int:
    """Persist a thread, run the planning agent and print the thread's UUID."""
    validate_inputs(directive_path, project_name)
    bootstrap_project_directory(project_name)

    from app.core.llm_factory import log_calls_to_stderr

    log_calls_to_stderr()

    repo = persistence.ThreadRepository(db_path=str(_resolve_db_path().absolute()))
    try:
        thread = await repo.create()
        context = load_context(project_name, directive_path)
        state = initialize_graph_state(context, thread)

        from app.core.agents.engineering import LSEAgent

        await LSEAgent().execute(state)
        print(f"Thread: {str(thread.UUID)}")
        return 0
    finally:
        await repo.close()


async def main(argv: list[str] | None = None) -> int:
    """Run the CLI and return its exit code. A ``ValueError`` propagates."""
    args = parse_arguments(argv)
    try:
        if args.dry_run:
            return await run_dry_run(args.directive, args.build)
        return await run_planning_workflow(args.directive, args.build)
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
