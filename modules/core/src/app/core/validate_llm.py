"""Operator gate: check Google LLM connectivity with one real ``generate`` call.

Run as ``python3 -m app.core.validate_llm``. The exit code (0 pass, 1 fail) is
the only machine-readable result; stdout is for the operator to read.
"""

import argparse
import asyncio
import sys

import app.core.config_loader as config_loader
import app.core.llm_factory as llm_factory


def validate_google(google_model: str | None = None) -> bool:
    """Return whether Google answers with non-empty text. Never raises.

    An unset or empty ``google_model`` takes the ``workflow.yaml`` default.
    """
    try:
        model = google_model or config_loader.get_default_gemini_model()
        client = llm_factory.create_llm_client(
            provider="google", model=model, timeout=30
        )
        result = asyncio.run(client.generate("", "Respond with the single word: ok"))
    except Exception as error:
        print(f"[google] FAIL: {type(error).__name__}: {error}")
        return False
    if not result.text:
        print(f"[google] FAIL: empty response from {model}")
        return False
    print(f"[google] OK: {model} responded")
    return True


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line; ``None`` reads ``sys.argv``."""
    parser = argparse.ArgumentParser(description="Check Google LLM connectivity.")
    parser.add_argument(
        "--google-model",
        default=None,
        help="Model to probe (default: defaults.gemini_model in workflow.yaml).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Return 0 when the Google probe succeeds, else 1."""
    args = parse_arguments(argv)
    return 0 if validate_google(args.google_model) else 1


if __name__ == "__main__":
    sys.exit(main())
