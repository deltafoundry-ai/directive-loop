"""Operator CLI: run the Lead Systems Engineer planning workflow for a directive."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "src"))

from dotenv import load_dotenv

load_dotenv()

import argparse
import asyncio
import inspect
import os
import re
import traceback

import app.core.persistence as persistence

_PROJECT_NAME_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z")


def _app_root_exists() -> bool:
    return Path("/app").exists()


def _resolve_db_path() -> Path:
    root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if root:
        return Path(root) / "data" / "threads.db"
    if _app_root_exists():
        return Path("/app/data/threads.db")
    return Path.cwd() / "data" / "threads.db"


def _resolve_project_path() -> Path:
    root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if root:
        return Path(root) / "data"
    if _app_root_exists():
        return Path("/app/data")
    return Path.cwd() / "data"


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments (``None`` falls back to ``sys.argv[1:]``)."""
    parser = argparse.ArgumentParser(
        description="Run the planning workflow for a strategic directive."
    )
    tokens = list(sys.argv[1:] if argv is None else argv)
    for index, token in enumerate(tokens):
        if token == "--project" or token.startswith("--project="):
            if token == "--project":
                value = tokens[index + 1] if index + 1 < len(tokens) else ""
            else:
                value = token.split("=", 1)[1]
            parser.error(f"--project is not a flag; did you mean --build {value}?")
    parser.add_argument(
        "--directive", type=str, required=True, help="Path to the directive file."
    )
    parser.add_argument(
        "--build", type=str, required=True, help="Name of the build to plan."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate inputs and create the milestones directory; no LLM call.",
    )
    return parser.parse_args(argv)


def validate_inputs(directive_path: str, project_name: str) -> None:
    """Existence check first, then the project-name regex."""
    if not Path(directive_path).is_file():
        raise FileNotFoundError(f"Directive file not found: {directive_path}")
    if not project_name or _PROJECT_NAME_RE.match(project_name) is None:
        raise ValueError(f"Invalid project name: {project_name!r}")


def bootstrap_project_directory(project_name: str) -> Path:
    """Create and return ``data/<project_name>/.ai/milestones``."""
    milestones = (
        (_resolve_project_path() / project_name).absolute() / ".ai" / "milestones"
    )
    milestones.mkdir(parents=True, exist_ok=True)
    return milestones


def load_context(project_name: str, directive_path: str) -> dict:
    directive = Path(directive_path).read_text(encoding="utf-8")
    return {
        "project_name": project_name,
        "project_root": (_resolve_project_path() / project_name).absolute(),
        "directive": directive,
        "directive_path": str(Path(directive_path).absolute()),
    }


def initialize_graph_state(context: dict, thread: persistence.Thread) -> dict:
    """Sole constructor of the workflow's initial GraphState dict."""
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
    validate_inputs(directive_path, project_name)
    bootstrap_project_directory(project_name)
    context = load_context(project_name, directive_path)
    print(f"[DRY RUN] Project: {context['project_name']}")
    print(f"[DRY RUN] Directive: {context['directive_path']}")
    return 0


async def run_planning_workflow(directive_path: str, project_name: str) -> int:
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
        return 0
    finally:
        closing = repo.close()
        if inspect.isawaitable(closing):
            await closing


async def main(argv: list[str] | None = None) -> int:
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
