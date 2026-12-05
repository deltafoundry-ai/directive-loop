"""Carry check CLI: resolve a directive's golden ``*Carry:*`` references against its contract."""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "src"))

from app.core.agents.engineering import _carry_resolutions  # noqa: E402


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the CLI arguments (``None`` reads ``sys.argv[1:]``)."""
    parser = argparse.ArgumentParser(
        description="Check that a directive's carried references resolve against its contract."
    )
    parser.add_argument("--directive", required=True, help="Path to the directive markdown file")
    return parser.parse_args(argv)


def check_carry(directive_path: str) -> int:
    """Print each resolved reference and its items; return the process exit code."""
    directive = Path(directive_path)
    if not directive.is_file():
        print(f"Error: Directive file not found: {directive_path}", file=sys.stderr)
        return 1
    golden = directive.with_suffix(".golden.md")
    contract = directive.with_suffix(".contract.md")
    if not golden.exists():
        print(f"Error: Golden sidecar not found: {golden}", file=sys.stderr)
        return 1
    golden_text = golden.read_text(encoding="utf-8")
    contract_text = contract.read_text(encoding="utf-8") if contract.exists() else ""
    try:
        resolutions = _carry_resolutions(golden_text, contract_text)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    references = 0
    warnings = 0
    for ordinal in sorted(resolutions):
        for ref, _text, items in resolutions[ordinal]:
            references += 1
            print(f"Golden bullet {ordinal}: {ref}")
            for number, lines, lazy in items:
                unit = "line" if lines == 1 else "lines"
                print(f"  item {number}: {lines} {unit}")
                if lazy:
                    warnings += 1
                    print(
                        f"  WARNING: item {number} is followed directly by an "
                        "unindented line, which is not carried"
                    )
    print(f"{references} reference(s) resolved, {warnings} warning(s).")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run the check; return the process exit code."""
    return check_carry(parse_arguments(argv).directive)


if __name__ == "__main__":
    sys.exit(main())
