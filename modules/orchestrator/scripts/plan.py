"""Operator-facing planning CLI.

Validates a directive and a build name, bootstraps ``data/<build>/.ai/milestones/``,
persists a workflow thread in ``threads.db`` and dispatches ``LSEAgent().execute``.
"""
import argparse
import asyncio
import os
import re
import sys
import traceback
from pathlib import Path

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "src"))

load_dotenv()

import app.core.persistence as persistence  # noqa: E402
from app.core.state import GraphState  # noqa: E402

_PROJECT_NAME_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z")


def _app_root_exists() -> bool:
    """Return True when running in the container (``/app`` exists)."""
    return Path("/app").exists()


def _resolve_db_path() -> Path:
    """Resolve ``<root>/data/threads.db``: env root, then /app, then the working directory."""
    env_root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if env_root:
        return Path(env_root) / "data" / "threads.db"
    if _app_root_exists():
        return Path("/app/data/threads.db")
    return Path.cwd() / "data" / "threads.db"


def _resolve_project_path() -> Path:
    """Resolve the ``data`` directory that holds the builds (same three tiers as the DB)."""
    env_root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if env_root:
        return Path(env_root) / "data"
    if _app_root_exists():
        return Path("/app/data")
    return Path.cwd() / "data"


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the CLI arguments; ``None`` reads ``sys.argv[1:]``."""
    parser = argparse.ArgumentParser(
        description="Plan milestones for a directive.", allow_abbrev=False
    )
    parser.add_argument("--directive", required=True, help="Path to the directive file.")
    parser.add_argument("--build", required=True, help="Name of the build.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate inputs and create the milestones directory without planning.",
    )
    tokens = sys.argv[1:] if argv is None else argv
    for index, token in enumerate(tokens):
        if token == "--project" or token.startswith("--project="):
            if "=" in token:
                value = token.split("=", 1)[1]
            elif index + 1 < len(tokens):
                value = tokens[index + 1]
            else:
                value = "<value>"
            parser.error(f"--project is retired; did you mean --build {value}?")
    return parser.parse_args(argv)


def validate_inputs(directive_path: str, project_name: str) -> None:
    """Raise FileNotFoundError for a missing directive, then ValueError for a bad build name."""
    if not Path(directive_path).is_file():
        raise FileNotFoundError(directive_path)
    if not project_name or _PROJECT_NAME_RE.match(project_name) is None:
        raise ValueError(f"Invalid project name: {project_name!r}")


def bootstrap_project_directory(project_name: str) -> Path:
    """Create and return ``data/<project_name>/.ai/milestones``."""
    milestones_dir = (_resolve_project_path() / project_name).absolute() / ".ai" / "milestones"
    milestones_dir.mkdir(parents=True, exist_ok=True)
    return milestones_dir


def load_context(project_name: str, directive_path: str) -> dict:
    """Read the directive and return the planning context."""
    return {
        "project_name": project_name,
        "project_root": (_resolve_project_path() / project_name).absolute(),
        "directive": Path(directive_path).read_text(encoding="utf-8"),
        "directive_path": str(Path(directive_path).absolute()),
    }


def initialize_graph_state(context: dict, thread: "persistence.Thread") -> GraphState:
    """Build the initial GraphState (the sole constructor of it)."""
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


async def run_dry_run(directive_path: str, project_name: str) -> int:
    """Validate, bootstrap the directory and report; never plans or opens the database."""
    validate_inputs(directive_path, project_name)
    bootstrap_project_directory(project_name)
    context = load_context(project_name, directive_path)
    print(f"[DRY RUN] Project: {context['project_name']}")
    print(f"[DRY RUN] Directive: {context['directive_path']}")
    return 0


async def run_planning_workflow(directive_path: str, project_name: str) -> int:
    """Persist a thread, run the planning agent and print the thread UUID."""
    validate_inputs(directive_path, project_name)
    bootstrap_project_directory(project_name)
    context = load_context(project_name, directive_path)
    from app.core.agents.engineering import LSEAgent
    from app.core.llm_factory import log_calls_to_stderr

    log_calls_to_stderr()
    db_path = _resolve_db_path().absolute()
    repo = persistence.ThreadRepository(db_path=str(db_path))
    try:
        thread = await repo.create()
        state = initialize_graph_state(context, thread)
        await LSEAgent().execute(state)
        print(f"Thread: {str(thread.UUID)}")
    finally:
        await repo.close()
    return 0


async def main(argv: list[str] | None = None) -> int:
    """Run the CLI; return 0 on success, 1 on handled errors; a ValueError propagates."""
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
