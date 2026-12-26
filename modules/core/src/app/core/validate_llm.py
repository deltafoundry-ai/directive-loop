"""Operator-gate connectivity probe for the Google LLM provider.

Run with `python3 -m app.core.validate_llm`. Pass/fail is carried by the exit
code only; stdout is operator-facing legibility and must not be parsed.
"""
import argparse
import asyncio
import sys

import app.core.config_loader as config_loader
import app.core.llm_factory as llm_factory


def validate_google(google_model: str | None = None) -> bool:
    """Probe Google with a live generate call; True iff the response text is non-empty."""
    try:
        model = google_model or config_loader.get_default_gemini_model()
    except Exception as exc:
        print(f"[google] FAIL: could not resolve model: {exc}")
        return False

    try:
        client = llm_factory.create_llm_client(provider="google", model=model, timeout=30)
    except Exception as exc:
        print(f"[google] FAIL: could not create client for {model}: {exc}")
        return False

    try:
        result = asyncio.run(client.generate("", "Respond with the single word: ok"))
    except Exception as exc:
        print(f"[google] FAIL: {model}: {exc}")
        return False

    if result.text:
        print(f"[google] OK: {model} responded")
        return True
    print(f"[google] FAIL: {model} returned an empty response")
    return False


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate LLM provider connectivity.")
    parser.add_argument(
        "--google-model",
        default=None,
        help="Google model override (default: defaults.gemini_model from workflow.yaml)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_arguments(argv)
    return 0 if validate_google(args.google_model) else 1


if __name__ == "__main__":
    sys.exit(main())
