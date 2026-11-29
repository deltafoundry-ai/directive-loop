"""Operator-gate connectivity probe for the Google LLM provider.

Run as ``python3 -m app.core.validate_llm [--google-model MODEL]``. Pass/fail is carried by
the process exit code only (``0`` success, ``1`` failure); stdout is for the operator and
MUST NOT be parsed by downstream tooling.
"""
import argparse
import asyncio
import sys

import app.core.config_loader as config_loader
import app.core.llm_factory as llm_factory

_PROBE_PROMPT = "Respond with the single word: ok"


def validate_google(google_model: str | None = None) -> bool:
    """Probe Google with one real ``generate`` call; return ``True`` iff it returns non-empty text.

    Never raises: any failure prints a FAIL line and returns ``False``.
    """
    try:
        model = google_model or config_loader.get_default_gemini_model()
    except Exception as exc:
        print(f"[FAIL] Google: could not resolve model: {type(exc).__name__}: {exc}")
        return False

    try:
        client = llm_factory.create_llm_client(provider="google", model=model, timeout=30)
        result = asyncio.run(client.generate("", _PROBE_PROMPT))
    except Exception as exc:
        print(f"[FAIL] Google ({model}): {type(exc).__name__}: {exc}")
        return False

    text = result.text
    if not text:
        print(f"[FAIL] Google ({model}): empty response")
        return False
    print(f"[PASS] Google ({model}): {text.strip()!r}")
    return True


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the probe's command-line arguments."""
    parser = argparse.ArgumentParser(description="Probe Google LLM connectivity for the operator gate.")
    parser.add_argument(
        "--google-model",
        default=None,
        help="Gemini model to probe (default: defaults.gemini_model from workflow.yaml).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the Google probe; return ``0`` iff it succeeds, else ``1``."""
    args = parse_arguments(argv)
    return 0 if validate_google(args.google_model) else 1


if __name__ == "__main__":
    sys.exit(main())
