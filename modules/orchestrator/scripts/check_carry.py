"""Operator CLI: resolve a directive's ``*Carry:*`` lines against its contract."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "core" / "src"))

import argparse

from app.core.agents.engineering import _carry_resolutions


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments (``None`` falls back to ``sys.argv[1:]``)."""
    parser = argparse.ArgumentParser(
        description="Check that a directive's carry references resolve."
    )
    parser.add_argument(
        "--directive", type=str, required=True, help="Path to the directive file."
    )
    return parser.parse_args(argv)


def check_carry(directive_path: str) -> int:
    if not Path(directive_path).is_file():
        print(f"Error: Directive file not found: {directive_path}", file=sys.stderr)
        return 1
    golden = Path(directive_path).with_suffix(".golden.md")
    contract = Path(directive_path).with_suffix(".contract.md")
    if not golden.exists():
        print(f"Error: Golden sidecar not found: {golden}", file=sys.stderr)
        return 1
    contract_text = contract.read_text(encoding="utf-8") if contract.exists() else ""
    golden_text = golden.read_text(encoding="utf-8")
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
                print(f"  item {number}: {lines} line" + ("" if lines == 1 else "s"))
                if lazy:
                    warnings += 1
                    print(
                        f"  WARNING: item {number} is followed directly by an "
                        "unindented line, which is not carried"
                    )
    print(f"{references} reference(s) resolved, {warnings} warning(s).")
    return 0


def main(argv: list[str] | None = None) -> int:
    return check_carry(parse_arguments(argv).directive)


if __name__ == "__main__":
    sys.exit(main())
