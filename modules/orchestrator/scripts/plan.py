"""Operator-facing planning CLI.

Usage:
    python modules/orchestrator/scripts/plan.py --directive <path> --project <name> [--dry-run]
"""

import argparse
import asyncio
import os
import re
import sys
import traceback
from pathlib import Path
from typing import Any, Dict

from dotenv import load_dotenv

_MODULES_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_MODULES_DIR / "orchestrator" / "src"))
sys.path.insert(0, str(_MODULES_DIR / "core" / "src"))

load_dotenv()

import app.core.persistence as persistence  # noqa: E402
from app.core.state import GraphState  # noqa: E402

_PROJECT_NAME_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z")


def _app_root_exists() -> bool:
    """Return whether the in-container ``/app`` root exists."""
    return Path("/app").exists()


def _resolve_db_path() -> Path:
    """Resolve the canonical ``threads.db`` path (env root, then ``/app``, then cwd)."""
    root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if root:
        return Path(root) / "data" / "threads.db"
    if _app_root_exists():
        return Path("/app/data/threads.db")
    return Path.cwd() / "data" / "threads.db"


def _resolve_project_path() -> Path:
    """Resolve the ``data`` directory that holds the project directories."""
    root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if root:
        return Path(root) / "data"
    if _app_root_exists():
        return Path("/app/data")
    return Path.cwd() / "data"


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments (``None`` reads ``sys.argv[1:]``)."""
    parser = argparse.ArgumentParser(description="Plan milestones for a directive.")
    parser.add_argument("--directive", required=True, type=str, help="Path to the directive file")
    parser.add_argument("--project", required=True, type=str, help="Target project name")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate inputs and print a summary without calling the LLM",
    )
    return parser.parse_args(argv)


def validate_inputs(directive_path: str | Path, project_name: str) -> None:
    """Check the directive exists (first), then that the project name is well formed."""
    if not Path(directive_path).is_file():
        raise FileNotFoundError(f"Directive file not found: {directive_path}")
    if not project_name or _PROJECT_NAME_RE.match(project_name) is None:
        raise ValueError(f"Invalid project name: {project_name!r}")


def bootstrap_project_directory(project_name: str) -> Path:
    """Create and return ``<project>/.ai/milestones``."""
    milestones_dir = (_resolve_project_path() / project_name).absolute() / ".ai" / "milestones"
    milestones_dir.mkdir(parents=True, exist_ok=True)
    return milestones_dir


def load_context(project_name: str, directive_path: str | Path) -> Dict[str, Any]:
    """Read the directive and describe the project."""
    directive = Path(directive_path).read_text(encoding="utf-8")
    project_root = (_resolve_project_path() / project_name).absolute()
    return {
        "project_name": project_name,
        "project_root": project_root,
        "directive": directive,
        "directive_path": str(Path(directive_path).absolute()),
    }


def initialize_graph_state(context: Dict[str, Any], thread: Any) -> GraphState:
    """Build the initial workflow state from ``context`` and the already-persisted ``thread``."""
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


async def run_dry_run(directive_path: str | Path, project_name: str) -> int:
    """Validate, bootstrap and summarize; reach no agent, LLM client or repository."""
    validate_inputs(directive_path, project_name)
    bootstrap_project_directory(project_name)
    context = load_context(project_name, directive_path)
    print(f"[DRY RUN] Project: {context['project_name']}")
    print(f"[DRY RUN] Directive: {context['directive_path']}")
    return 0


async def run_planning_workflow(directive_path: str | Path, project_name: str) -> int:
    """Create a persisted thread and run the Lead Systems Engineer over the directive."""
    validate_inputs(directive_path, project_name)
    bootstrap_project_directory(project_name)

    from app.core.agents.engineering import LSEAgent
    from app.core.llm_factory import log_calls_to_stderr

    log_calls_to_stderr()
    db_path = _resolve_db_path().absolute()
    repo = persistence.ThreadRepository(db_path=str(db_path))
    try:
        thread = await repo.create()
        context = load_context(project_name, directive_path)
        state = initialize_graph_state(context, thread)
        await LSEAgent().execute(state)
        print(f"Thread: {str(thread.UUID)}")
    finally:
        await repo.close()
    return 0


async def main(argv: list[str] | None = None) -> int:
    """Run the planning CLI; return the process exit code."""
    args = parse_arguments(argv)
    try:
        if args.dry_run:
            return await run_dry_run(args.directive, args.project)
        return await run_planning_workflow(args.directive, args.project)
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
