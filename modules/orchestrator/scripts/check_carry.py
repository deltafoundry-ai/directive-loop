"""Operator pre-flight: check a directive's `*Carry:*` references before planning."""

import sys
from pathlib import Path

# Unconditional, and ahead of every `app.*` import: this file also runs bare.
_MODULES_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_MODULES_DIR / "orchestrator" / "src"))
sys.path.insert(0, str(_MODULES_DIR / "core" / "src"))

import argparse

from app.core.agents.engineering import _carry_resolutions


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line; `None` reads `sys.argv[1:]`."""
    parser = argparse.ArgumentParser(
        description="Check that a directive's *Carry:* references resolve."
    )
    parser.add_argument("--directive", required=True, help="path to the directive file")
    return parser.parse_args(argv)


def check_carry(directive_path: str) -> int:
    """Print what each reference routes; return 1 if the check cannot pass."""
    if not Path(directive_path).is_file():
        print(f"Error: Directive file not found: {directive_path}", file=sys.stderr)
        return 1

    golden = Path(directive_path).with_suffix(".golden.md")
    contract = Path(directive_path).with_suffix(".contract.md")
    if not golden.is_file():
        print(f"Error: Golden sidecar not found: {golden}", file=sys.stderr)
        return 1
    contract_text = contract.read_text(encoding="utf-8") if contract.is_file() else ""
    golden_text = golden.read_text(encoding="utf-8")

    try:
        resolutions = _carry_resolutions(golden_text, contract_text)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    references = 0
    warnings = 0
    for ordinal in sorted(resolutions):
        for ref, _, items in resolutions[ordinal]:
            references += 1
            print(f"Golden bullet {ordinal}: {ref}")
            for number, lines, lazy in items:
                print(f"  item {number}: {lines} {'line' if lines == 1 else 'lines'}")
                if lazy:
                    warnings += 1
                    print(
                        f"  WARNING: item {number} is followed directly by an unindented "
                        "line, which is not carried"
                    )
    print(f"{references} reference(s) resolved, {warnings} warning(s).")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run the check named on the command line; return the exit code."""
    return check_carry(parse_arguments(argv).directive)


if __name__ == "__main__":
    sys.exit(main())
