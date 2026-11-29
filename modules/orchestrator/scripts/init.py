"""Operator CLI: initialize a new target project from a blueprint template.

Usage:
    python modules/orchestrator/scripts/init.py --name <name> --template <template>
        [--no-runtime] [--source <satellite root>]

User progress goes to stdout, operator-facing errors go to stderr with an ``Error: `` prefix, and
the logger ``scripts.init`` emits only its three registered lines.
"""
import argparse
import asyncio
import logging
import sys

import app.orchestrator.bootstrap as bootstrap

logger = logging.getLogger("scripts.init")


def setup_logging() -> None:
    """Configure root logging for the CLI run."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the init CLI flags; ``argv=None`` reads ``sys.argv[1:]``."""
    parser = argparse.ArgumentParser(description="Initialize a new project from a blueprint template.")
    parser.add_argument("--name", type=str, required=True, help="Target project name.")
    parser.add_argument(
        "--template",
        type=str,
        default="epoch-framework",
        help="Blueprint template directory name (default: epoch-framework).",
    )
    parser.add_argument(
        "--no-runtime",
        action="store_true",
        default=False,
        help="Skip starting the target runtime after initialization.",
    )
    parser.add_argument(
        "--source",
        type=str,
        default=None,
        help="Satellite source root to take the template and asset trees from.",
    )
    return parser.parse_args(argv)


async def main(argv: list[str] | None = None) -> int:
    setup_logging()
    args = parse_arguments(argv)

    try:
        logger.info("Initializing project %s from template %s", args.name, args.template)
        project_path = await bootstrap.init_project(name=args.name, template=args.template, source=args.source)
        print("Project initialized.")

        if not args.no_runtime:
            logger.info("Starting target runtime at %s", project_path)
            await bootstrap.start_target_runtime(project_path)
            print("Runtime active.")
    except bootstrap.BlueprintValidationError as e:
        print(f"Error: Blueprint validation failed: {e}", file=sys.stderr)
        return 1
    except bootstrap.BootstrapError as e:
        print(f"Error: Project initialization failed: {e}", file=sys.stderr)
        return 1
    except TimeoutError:
        print("Error: Target runtime failed to start within timeout", file=sys.stderr)
        return 1
    except FileNotFoundError as e:
        print(f"Error: Required file or directory not found: {e}", file=sys.stderr)
        return 1
    except Exception:
        logger.exception("An unexpected error occurred")
        print("Error: An unexpected error occurred", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
