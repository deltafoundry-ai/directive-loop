"""Operator gate: live Google LLM connectivity check (``python3 -m app.core.validate_llm``)."""
import argparse
import asyncio
import sys

import app.core.config_loader as config_loader
import app.core.llm_factory as llm_factory


def validate_google(google_model: str | None = None) -> bool:
    """Probe Google with a real generate call; return True iff it yields non-empty text."""
    try:
        model = google_model or config_loader.get_default_gemini_model()
    except Exception as exc:
        print(f"Google: FAIL (could not resolve model: {exc})")
        return False
    try:
        client = llm_factory.create_llm_client(provider="google", model=model, timeout=30)
    except Exception as exc:
        print(f"Google ({model}): FAIL (client construction: {exc})")
        return False
    try:
        result = asyncio.run(client.generate("", "Respond with the single word: ok"))
    except Exception as exc:
        print(f"Google ({model}): FAIL ({exc})")
        return False
    if bool(result.text):
        print(f"Google ({model}): OK")
        return True
    print(f"Google ({model}): FAIL (empty response)")
    return False


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate Google LLM connectivity.")
    parser.add_argument(
        "--google-model",
        default=None,
        help="Google model name (default: defaults.gemini_model from workflow.yaml).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_arguments(argv)
    return 0 if validate_google(args.google_model) else 1


if __name__ == "__main__":
    sys.exit(main())
