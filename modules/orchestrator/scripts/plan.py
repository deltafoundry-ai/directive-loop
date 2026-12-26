"""Operator CLI: plan a directive into milestone specs with the LSE agent."""
import argparse
import asyncio
import os
import re
import sys
import traceback
from pathlib import Path

from dotenv import load_dotenv

_MODULES_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_MODULES_DIR / "orchestrator" / "src"))
sys.path.insert(0, str(_MODULES_DIR / "core" / "src"))

load_dotenv()

import app.core.persistence as persistence  # noqa: E402

PROJECT_NAME_PATTERN = r"^(?!.*\.\.)[A-Za-z0-9_-][A-Za-z0-9._-]*\Z"
_PROJECT_NAME_RE = re.compile(PROJECT_NAME_PATTERN)


def _app_root_exists() -> bool:
    return Path("/app").exists()


def _resolve_db_path() -> Path:
    """The shared thread database: {root}/data/threads.db at every tier."""
    framework_root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if framework_root:
        return Path(framework_root) / "data" / "threads.db"
    if _app_root_exists():
        return Path("/app/data/threads.db")
    return Path.cwd() / "data" / "threads.db"


def _resolve_project_path() -> Path:
    """The directory holding every project: {root}/data."""
    framework_root = os.environ.get("DELTA_FRAMEWORK_ROOT")
    if framework_root:
        return Path(framework_root) / "data"
    if _app_root_exists():
        return Path("/app/data")
    return Path.cwd() / "data"


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Plan a strategic directive into milestone specifications."
    )
    parser.add_argument("--directive", type=str, required=True, help="Path to the directive file")
    parser.add_argument(
        "--build", type=str, default=None, help="Build/project name (required)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Validate inputs and create the milestones directory without planning",
    )
    parser.add_argument("--project", type=str, default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.project is not None:
        parser.error(f"--project is not supported; did you mean --build {args.project}?")
    if args.build is None:
        parser.error("the following arguments are required: --build")
    return args


def validate_inputs(directive_path: str, project_name: str) -> None:
    """Check the directive file first, then the project name."""
    if not Path(directive_path).is_file():
        raise FileNotFoundError(f"Directive file not found: {directive_path}")
    if not project_name or _PROJECT_NAME_RE.match(project_name) is None:
        raise ValueError(f"Invalid project name: {project_name!r}")


def bootstrap_project_directory(project_name: str) -> Path:
    """Create and return data/<project>/.ai/milestones."""
    milestones_dir = (_resolve_project_path() / project_name).absolute() / ".ai" / "milestones"
    milestones_dir.mkdir(parents=True, exist_ok=True)
    return milestones_dir


def load_context(project_name: str, directive_path: str) -> dict:
    directive = Path(directive_path).read_text(encoding="utf-8")
    return {
        "project_name": project_name,
        "project_root": (_resolve_project_path() / project_name).absolute(),
        "directive": directive,
        "directive_path": str(Path(directive_path).absolute()),
    }


def initialize_graph_state(context: dict, thread: persistence.Thread) -> dict:
    return {
        "agent_name": "lead_systems_engineer",
        "directive": context["directive"],
        "project_context": str(context["project_root"]),
        "milestones_content": [],
        "metadata": {
            "thread": thread,
            "directive_path": context["directive_path"],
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
        agent = LSEAgent()
        await agent.execute(state)
        print(f"Thread: {thread.UUID}")
    finally:
        await repo.close()
    return 0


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
