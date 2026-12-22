"""Operator-gate check that the Google LLM answers a real request.

Run with ``python3 -m app.core.validate_llm``. The exit code is the result;
the printed status line is for the operator only.
"""
import argparse
import asyncio
import sys

import app.core.config_loader as config_loader
import app.core.llm_factory as llm_factory


def validate_google(google_model: str | None = None) -> bool:
    """Send one real request to Google and return whether it answered with text.

    An empty ``google_model`` falls back to the configured default.
    """
    try:
        model = google_model or config_loader.get_default_gemini_model()
        # The factory only constructs, so a real call is what tests the key and network.
        client = llm_factory.create_llm_client(provider="google", model=model, timeout=30)
        result = asyncio.run(client.generate("", "Respond with the single word: ok"))
        if not result.text:
            print(f"[google] FAIL: empty response from {model}")
            return False
    except Exception as exc:
        print(f"[google] FAIL: {type(exc).__name__}: {exc}")
        return False
    print(f"[google] OK: {model} responded")
    return True


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(description="Check Google LLM connectivity.")
    parser.add_argument(
        "--google-model",
        default=None,
        help="Gemini model to probe (default: defaults.gemini_model in workflow.yaml).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Return ``0`` if the probe succeeds, else ``1``."""
    args = parse_arguments(argv)
    return 0 if validate_google(args.google_model) else 1


if __name__ == "__main__":
    sys.exit(main())
