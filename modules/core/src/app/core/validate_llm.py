"""Operator check that the Google provider answers: `python3 -m app.core.validate_llm`.

The exit code is the only machine-readable result; stdout is for the operator.
"""

import argparse
import asyncio
import sys

import app.core.config_loader as config_loader
import app.core.llm_factory as llm_factory

_PROBE_PROMPT = "Respond with the single word: ok"
_TIMEOUT_SECONDS = 30


def validate_google(google_model: str | None = None) -> bool:
    """Send one real request to Google; return True iff it answers with text."""
    try:
        model = google_model or config_loader.get_default_gemini_model()
        client = llm_factory.create_llm_client(
            provider="google", model=model, timeout=_TIMEOUT_SECONDS
        )
        result = asyncio.run(client.generate("", _PROBE_PROMPT))
    except Exception as error:
        print(f"FAIL google: {type(error).__name__}: {error}")
        return False

    if not result.text:
        print(f"FAIL google: model {model} returned no text ({result.finish_reason!r})")
        return False

    print(f"PASS google: model {model} responded")
    return True


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Check Google LLM connectivity.")
    parser.add_argument(
        "--google-model",
        default=None,
        help="Model to probe (default: defaults.gemini_model in workflow.yaml).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_arguments(argv)
    return 0 if validate_google(args.google_model) else 1


if __name__ == "__main__":
    sys.exit(main())
