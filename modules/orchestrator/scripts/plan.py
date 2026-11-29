"""Operator CLI: plan a directive into milestone specifications with the Lead Systems Engineer.

Usage:
    python modules/orchestrator/scripts/plan.py --directive <path> --build <name> [--dry-run]

Operator reporting goes through ``print()`` only: stdout for progress, stderr for errors.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "src"))

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

import argparse  # noqa: E402
import asyncio  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import traceback  # noqa: E402
from typing import Dict  # noqa: E402

import app.core.persistence as persistence  # noqa: E402
from app.core.state import GraphState  # noqa: E402

PROJECT_NAME_PATTERN = r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"
_PROJECT_NAME_RE = re.compile(PROJECT_NAME_PATTERN)

_THREAD_DB_FILENAME = "threads.db"


def _app_root_exists() -> bool:
    return Path("/app").exists()


def _framework_root() -> Path:
    """Return the framework root: ``DELTA_FRAMEWORK_ROOT``, then ``/app``, then the cwd."""
    env_root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if env_root:
        return Path(env_root)
    if _app_root_exists():
        return Path("/app")
    return Path.cwd()


def _resolve_db_path() -> Path:
    """Return the shared thread database, ``{root}/data/threads.db``."""
    return _framework_root() / "data" / _THREAD_DB_FILENAME


def _resolve_project_path() -> Path:
    """Return the ``data`` directory that holds every ``<project>/`` (not the framework root)."""
    return _framework_root() / "data"


class _RefuseProject(argparse.Action):
    """Refuse the retired ``--project`` flag at parse time, pointing at ``--build``."""

    def __call__(self, parser, namespace, values, option_string=None) -> None:
        name = values if values else "<name>"
        parser.error(f"argument --project is no longer accepted; did you mean --build {name}?")


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the plan CLI flags; ``argv=None`` reads ``sys.argv[1:]``."""
    parser = argparse.ArgumentParser(description="Plan a directive into milestone specifications.")
    parser.add_argument("--directive", type=str, required=True, help="Path to the directive file.")
    parser.add_argument("--build", type=str, required=True, help="Build (project) name under data/.")
    parser.add_argument("--project", nargs="?", action=_RefuseProject, help=argparse.SUPPRESS)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Validate inputs and bootstrap the project directory without planning.",
    )
    return parser.parse_args(argv)


def validate_inputs(directive_path: str, project_name: str) -> None:
    """Raise ``FileNotFoundError`` for a missing directive, then ``ValueError`` for a bad name."""
    if not Path(directive_path).is_file():
        raise FileNotFoundError(f"Directive file not found: {directive_path}")
    if not _PROJECT_NAME_RE.match(project_name):
        raise ValueError(
            f"Invalid project name {project_name!r}: must match {PROJECT_NAME_PATTERN}"
        )


def bootstrap_project_directory(project_name: str) -> Path:
    """Create ``data/{project_name}/.ai/milestones/`` and return that milestones directory."""
    milestones_dir = (_resolve_project_path() / project_name).absolute() / ".ai" / "milestones"
    milestones_dir.mkdir(parents=True, exist_ok=True)
    return milestones_dir


def load_context(project_name: str, directive_path: str) -> Dict:
    """Return the planning context: project name and root, directive content and path."""
    directive = Path(directive_path).read_text(encoding="utf-8")
    return {
        "project_name": project_name,
        "project_root": (_resolve_project_path() / project_name).absolute(),
        "directive": directive,
        "directive_path": str(Path(directive_path).absolute()),
    }


def initialize_graph_state(context: Dict, thread: persistence.Thread) -> GraphState:
    """Build the initial planning ``GraphState``; the sole constructor of the full state."""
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
    """Validate, bootstrap and summarize without any agent, LLM client or repository."""
    validate_inputs(directive_path, project_name)
    bootstrap_project_directory(project_name)
    context = load_context(project_name, directive_path)
    print(f"[DRY RUN] Project: {context['project_name']}")
    print(f"[DRY RUN] Directive: {context['directive_path']}")
    return 0


async def run_planning_workflow(directive_path, project_name) -> int:
    """Persist a thread, run the Lead Systems Engineer over the directive and print the thread."""
    validate_inputs(directive_path, project_name)
    bootstrap_project_directory(project_name)

    from app.core.agents.engineering import LSEAgent
    from app.core.llm_factory import log_calls_to_stderr

    log_calls_to_stderr()

    context = load_context(project_name, directive_path)
    db_path = _resolve_db_path().absolute()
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
