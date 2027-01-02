"""Initialize a project and, unless told not to, start its runtime."""

import argparse
import asyncio
import logging
import sys

import app.orchestrator.bootstrap as bootstrap

# A literal name: __name__ is "__main__" when this file runs as a script.
logger = logging.getLogger("scripts.init")


def setup_logging() -> None:
    """Configure logging for a command-line run."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse ``argv``, or ``sys.argv[1:]`` when it is ``None``."""
    parser = argparse.ArgumentParser(description="Initialize a new project.")
    parser.add_argument("--name", required=True, help="Target project name.")
    parser.add_argument(
        "--template",
        default="epoch-framework",
        help="Directory under scaffold/ to instantiate (default: %(default)s).",
    )
    parser.add_argument(
        "--no-runtime",
        action="store_true",
        help="Create the project without starting its containers.",
    )
    parser.add_argument(
        "--source",
        default=None,
        help="Satellite root to take the template and asset trees from.",
    )
    return parser.parse_args(argv)


async def main(argv: list[str] | None = None) -> int:
    """Run the initialization workflow.

    Returns:
        ``0`` on success, ``1`` on any error of the workflow.

    Raises:
        SystemExit: The arguments are unusable (``argparse``, code ``2``).
    """
    setup_logging()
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
    except bootstrap.BlueprintValidationError as details:
        print(f"Error: Blueprint validation failed: {details}", file=sys.stderr)
        return 1
    except bootstrap.BootstrapError as details:
        print(f"Error: Project initialization failed: {details}", file=sys.stderr)
        return 1
    except TimeoutError:
        print("Error: Target runtime failed to start within timeout", file=sys.stderr)
        return 1
    except FileNotFoundError as details:
        print(f"Error: Required file or directory not found: {details}", file=sys.stderr)
        return 1
    except Exception:
        logger.exception("An unexpected error occurred")
        print("Error: An unexpected error occurred", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
