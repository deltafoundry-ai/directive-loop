"""Operator entry point: plan a strategic directive into milestone files."""

import sys
from pathlib import Path

from dotenv import load_dotenv

# Unconditional, and ahead of every `app.*` import: this file also runs bare.
_MODULES_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_MODULES_DIR / "orchestrator" / "src"))
sys.path.insert(0, str(_MODULES_DIR / "core" / "src"))
load_dotenv()

import argparse
import asyncio
import os
import re
import traceback

import app.core.persistence as persistence
from app.core.state import GraphState

# C-013: byte-identical in every CLI that takes a build name.
_PROJECT_NAME_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z")


def _app_root_exists() -> bool:
    return Path("/app").exists()


def _resolve_db_path() -> Path:
    """Return the thread database shared with the Foreman (C-009)."""
    root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if root:
        return Path(root) / "data" / "threads.db"
    if _app_root_exists():
        return Path("/app/data/threads.db")
    return Path.cwd() / "data" / "threads.db"


def _resolve_project_path() -> Path:
    """Return the `data` directory that holds the projects."""
    root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if root:
        return Path(root) / "data"
    if _app_root_exists():
        return Path("/app/data")
    return Path.cwd() / "data"


def _refuse_project_flag(parser: argparse.ArgumentParser, argv: list[str]) -> None:
    """Exit 2 on `--project`, before argparse can report anything else."""
    for index, token in enumerate(argv):
        flag, equals, value = token.partition("=")
        if flag != "--project":
            continue
        if not equals:
            following = argv[index + 1 : index + 2]
            value = following[0] if following and not following[0].startswith("-") else ""
        # Not `parser.error`: its usage line names the other flags.
        parser.exit(
            2,
            f"{parser.prog}: error: --project is not a flag; did you mean --build {value}?\n",
        )


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line; `None` reads `sys.argv[1:]`."""
    parser = argparse.ArgumentParser(
        description="Plan a strategic directive into milestone files."
    )
    parser.add_argument("--directive", required=True, help="path to the directive file")
    parser.add_argument("--build", required=True, help="name of the build under data/")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="check the inputs and create the project directory without planning",
    )
    _refuse_project_flag(parser, sys.argv[1:] if argv is None else argv)
    return parser.parse_args(argv)


def validate_inputs(directive_path: str | Path, project_name: str) -> None:
    """Check the directive file first, then the project name."""
    if not Path(directive_path).is_file():
        raise FileNotFoundError(f"Directive file not found: {directive_path}")
    if not _PROJECT_NAME_RE.fullmatch(project_name):
        raise ValueError(
            f"Invalid project name {project_name!r}: it must match {_PROJECT_NAME_RE.pattern}"
        )


def bootstrap_project_directory(project_name: str) -> Path:
    """Create the project's milestones directory, if needed, and return it."""
    milestones = (_resolve_project_path() / project_name).absolute() / ".ai" / "milestones"
    milestones.mkdir(parents=True, exist_ok=True)
    return milestones


def load_context(project_name: str, directive_path: str | Path) -> dict:
    """Read the directive and locate the project it plans."""
    return {
        "project_name": project_name,
        "project_root": (_resolve_project_path() / project_name).absolute(),
        "directive": Path(directive_path).read_text(encoding="utf-8"),
        "directive_path": str(Path(directive_path).absolute()),
    }


def initialize_graph_state(context: dict, thread: persistence.Thread) -> GraphState:
    """Build the initial planning state around an already persisted thread."""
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
    """Check the inputs and create the project directory; plan nothing."""
    validate_inputs(directive_path, project_name)
    bootstrap_project_directory(project_name)
    context = load_context(project_name, directive_path)
    print(f"[DRY RUN] Project: {context['project_name']}")
    print(f"[DRY RUN] Directive: {context['directive_path']}")
    return 0


async def run_planning_workflow(directive_path: str | Path, project_name: str) -> int:
    """Persist a thread, run the Lead Systems Engineer and print the thread's UUID."""
    validate_inputs(directive_path, project_name)
    bootstrap_project_directory(project_name)

    from app.core.agents.engineering import LSEAgent
    from app.core.llm_factory import log_calls_to_stderr

    log_calls_to_stderr()
    context = load_context(project_name, directive_path)
    repo = persistence.ThreadRepository(db_path=str(_resolve_db_path().absolute()))
    try:
        thread = await repo.create()
        state = initialize_graph_state(context, thread)
        agent = LSEAgent()
        await agent.execute(state)
        print(f"Thread: {thread.UUID}")
        return 0
    finally:
        await repo.close()


async def main(argv: list[str] | None = None) -> int:
    """Run the dry run or the planning workflow; return the exit code."""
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
