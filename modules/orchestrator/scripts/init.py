"""Operator entry point: initialize a project and start its runtime."""

import argparse
import asyncio
import logging
import sys

import app.orchestrator.bootstrap as bootstrap

# Literal name: `__name__` is "__main__" when this file runs as a script.
logger = logging.getLogger("scripts.init")


def setup_logging() -> None:
    """Configure root logging for a CLI run."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line; `None` reads `sys.argv[1:]`."""
    parser = argparse.ArgumentParser(description="Initialize a new project.")
    parser.add_argument("--name", required=True, help="target project name")
    parser.add_argument(
        "--template",
        default="epoch-framework",
        help="scaffold template (default: %(default)s)",
    )
    parser.add_argument(
        "--no-runtime",
        action="store_true",
        help="do not start the project's container runtime",
    )
    parser.add_argument(
        "--source",
        default=None,
        help="satellite root to take the template and assets from",
    )
    return parser.parse_args(argv)


async def main(argv: list[str] | None = None) -> int:
    """Run the initialization workflow; return 0 on success and 1 on failure."""
    setup_logging()
    # Outside the try: argparse's own exit 2 reaches the caller unchanged.
    args = parse_arguments(argv)

    try:
        logger.info(
            "Initializing project %s from template %s", args.name, args.template
        )
        project_path = await bootstrap.init_project(
            name=args.name, template=args.template, source=args.source
        )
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
