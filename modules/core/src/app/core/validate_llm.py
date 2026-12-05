"""Operator-gate probe of Google LLM connectivity: ``python3 -m app.core.validate_llm``.

Pass/fail is signalled by the process exit code only; stdout is for the operator to read.
"""

import argparse
import asyncio
import sys

import app.core.config_loader as config_loader
import app.core.llm_factory as llm_factory


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Probe Google LLM connectivity.")
    parser.add_argument(
        "--google-model",
        default=None,
        help="Google model name (default: defaults.gemini_model from workflow.yaml).",
    )
    return parser.parse_args(argv)


def validate_google(google_model: str | None = None) -> bool:
    """Make one real generate call; return True iff the reply text is non-empty. Never raises."""
    try:
        model = google_model or config_loader.get_default_gemini_model()
        client = llm_factory.create_llm_client(provider="google", model=model, timeout=30)
        result = asyncio.run(client.generate("", "Respond with the single word: ok"))
    except Exception as exc:
        print(f"Google: FAIL ({type(exc).__name__}: {exc})")
        return False
    if not result.text:
        print(f"Google: FAIL (model {model} returned empty text)")
        return False
    print(f"Google: OK (model {model})")
    return True


def main(argv: list[str] | None = None) -> int:
    args = parse_arguments(argv)
    return 0 if validate_google(args.google_model) else 1


if __name__ == "__main__":
    sys.exit(main())
