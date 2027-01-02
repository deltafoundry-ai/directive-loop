"""Resolve a directive's ``*Carry:*`` lines against its contract before a plan.

Makes no LLM call, opens no database and writes no file.
"""

import argparse
import sys
from pathlib import Path

# Unconditional: a guard would let another tree's src, already on the path, win.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "src"))

from app.core.agents.engineering import _carry_resolutions


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse ``argv``, or ``sys.argv[1:]`` when it is ``None``."""
    parser = argparse.ArgumentParser(
        description="Check a directive's carry references against its contract."
    )
    parser.add_argument("--directive", required=True, help="Directive file to check.")
    return parser.parse_args(argv)


def check_carry(directive_path: str) -> int:
    """Print what each golden bullet carries.

    Returns:
        ``0`` when every reference resolves, with or without warnings; ``1`` when
        a file is missing or a reference does not resolve.
    """
    if not Path(directive_path).is_file():
        print(f"Error: Directive file not found: {directive_path}", file=sys.stderr)
        return 1

    golden = Path(directive_path).with_suffix(".golden.md")
    contract = Path(directive_path).with_suffix(".contract.md")
    if not golden.is_file():
        print(f"Error: Golden sidecar not found: {golden}", file=sys.stderr)
        return 1
    golden_text = golden.read_text(encoding="utf-8")
    contract_text = contract.read_text(encoding="utf-8") if contract.is_file() else ""

    try:
        resolutions = _carry_resolutions(golden_text, contract_text)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    references = warnings = 0
    for ordinal in sorted(resolutions):
        for ref, _, items in resolutions[ordinal]:
            references += 1
            print(f"Golden bullet {ordinal}: {ref}")
            for number, lines, lazy in items:
                print(f"  item {number}: {lines} {'line' if lines == 1 else 'lines'}")
                if lazy:
                    warnings += 1
                    print(
                        f"  WARNING: item {number} is followed directly by an "
                        "unindented line, which is not carried"
                    )
    print(f"{references} reference(s) resolved, {warnings} warning(s).")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Check the directive named on the command line."""
    return check_carry(parse_arguments(argv).directive)


if __name__ == "__main__":
    sys.exit(main())
