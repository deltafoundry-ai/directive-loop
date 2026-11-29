"""Operator CLI: check a directive's golden ``*Carry:*`` references against its contract.

Usage:
    python modules/orchestrator/scripts/check_carry.py --directive <path>

Resolution is ``_carry_resolutions``'s; this script reports it and parses no carry line itself.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "src"))

from app.core.agents.engineering import _carry_resolutions  # noqa: E402

import argparse  # noqa: E402


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the carry-check flags; ``argv=None`` reads ``sys.argv[1:]``."""
    parser = argparse.ArgumentParser(
        description="Check a directive's golden *Carry:* references against its contract."
    )
    parser.add_argument("--directive", type=str, required=True, help="Path to the directive file.")
    return parser.parse_args(argv)


def check_carry(directive_path: str) -> int:
    """Resolve every golden carry reference and report it; ``1`` on any error, else ``0``."""
    if not Path(directive_path).is_file():
        print(f"Error: Directive file not found: {directive_path}", file=sys.stderr)
        return 1
    golden_path = Path(directive_path).with_suffix(".golden.md")
    contract_path = Path(directive_path).with_suffix(".contract.md")
    if not golden_path.exists():
        print(f"Error: Golden sidecar not found: {golden_path}", file=sys.stderr)
        return 1
    golden_text = golden_path.read_text(encoding="utf-8")
    contract_text = contract_path.read_text(encoding="utf-8") if contract_path.exists() else ""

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
                        f"  WARNING: item {number} is followed directly by an unindented line, "
                        "which is not carried"
                    )
    print(f"{references} reference(s) resolved, {warnings} warning(s).")
    return 0


def main(argv: list[str] | None = None) -> int:
    return check_carry(parse_arguments(argv).directive)


if __name__ == "__main__":
    sys.exit(main())
