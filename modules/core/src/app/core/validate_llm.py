"""Operator-gate LLM connectivity check: `python3 -m app.core.validate_llm`.

Pass/fail is carried solely by the process exit code; stdout is operator-facing only.
"""
import argparse
import asyncio
import sys

import app.core.llm_factory as llm_factory
from app.core import config_loader


def validate_google(google_model: str | None = None) -> bool:
    """Probe Google with a real generate call; return True on a non-empty reply, never raise."""
    try:
        model = google_model or config_loader.get_default_gemini_model()
    except Exception as exc:
        print(f"[google] FAIL: could not resolve model: {type(exc).__name__}: {exc}")
        return False

    try:
        client = llm_factory.create_llm_client(provider="google", model=model, timeout=30)
    except Exception as exc:
        print(f"[google] FAIL: could not construct client for {model}: {type(exc).__name__}: {exc}")
        return False

    try:
        result = asyncio.run(client.generate("", "Respond with the single word: ok"))
    except Exception as exc:
        print(f"[google] FAIL: {model}: {type(exc).__name__}: {exc}")
        return False

    if not result.text:
        print(f"[google] FAIL: {model}: empty response")
        return False

    print(f"[google] OK: {model} responded")
    return True


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate LLM provider connectivity.")
    parser.add_argument(
        "--google-model",
        default=None,
        help="Gemini model name (default: defaults.gemini_model from workflow.yaml)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_arguments(argv)
    return 0 if validate_google(args.google_model) else 1


if __name__ == "__main__":
    sys.exit(main())
