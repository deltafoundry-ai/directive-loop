"""Operator-gate connectivity check for the Google LLM provider.

Pass/fail is carried by the process exit code only; stdout is for the operator.
"""

import argparse
import asyncio
import sys

import app.core.config_loader as config_loader
import app.core.llm_factory as llm_factory


def validate_google(google_model: str | None = None) -> bool:
    """Run a real round-trip against Google; return True iff the reply text is non-empty."""
    try:
        model = google_model or config_loader.get_default_gemini_model()
        print(f"Validating Google provider with model: {model}")
        client = llm_factory.create_llm_client(
            provider="google", model=model, timeout=30
        )
        result = asyncio.run(client.generate("", "Respond with the single word: ok"))
        if not result.text:
            print("Google: FAIL (empty response)")
            return False
        print("Google: OK")
        return True
    except Exception as exc:
        print(f"Google: FAIL ({type(exc).__name__}: {exc})")
        return False


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate Google LLM connectivity (exit code 0 on success)."
    )
    parser.add_argument(
        "--google-model",
        type=str,
        default=None,
        help="Google model name (default: gemini_model from workflow.yaml).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_arguments(argv)
    return 0 if validate_google(google_model=args.google_model) else 1


if __name__ == "__main__":
    sys.exit(main())
