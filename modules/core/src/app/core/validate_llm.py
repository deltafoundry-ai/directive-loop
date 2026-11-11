"""Operator-gate script: probe the Google LLM provider with a real call.

Pass/fail is signalled ONLY through the process exit code. Stdout is operator-facing
legibility and MUST NOT be parsed by downstream tooling.
"""
import argparse
import asyncio
import sys

import app.core.config_loader as config_loader
import app.core.llm_factory as llm_factory


def validate_google(google_model: str | None = None) -> bool:
    """Probe Google with a real generate call; return True iff the reply text is non-empty."""
    try:
        model = google_model or config_loader.get_default_gemini_model()
    except Exception as exc:
        print(f"Google: FAIL (model resolution: {type(exc).__name__}: {exc})")
        return False
    try:
        client = llm_factory.create_llm_client(provider="google", model=model, timeout=30)
    except Exception as exc:
        print(f"Google ({model}): FAIL (client construction: {type(exc).__name__}: {exc})")
        return False
    try:
        result = asyncio.run(client.generate("", "Respond with the single word: ok"))
    except Exception as exc:
        print(f"Google ({model}): FAIL (generate: {type(exc).__name__}: {exc})")
        return False
    if result.text:
        print(f"Google ({model}): OK")
        return True
    print(f"Google ({model}): FAIL (empty response)")
    return False


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate LLM provider connectivity (Google).")
    parser.add_argument("--google-model", default=None, help="Gemini model (default: workflow.yaml)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_arguments(argv)
    return 0 if validate_google(args.google_model) else 1


if __name__ == "__main__":
    sys.exit(main())
