"""Operator CLI: check that a directive's carry references resolve against its contract."""
import argparse
import sys
from pathlib import Path

_MODULES_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_MODULES_DIR / "orchestrator" / "src"))
sys.path.insert(0, str(_MODULES_DIR / "core" / "src"))

from app.core.agents.engineering import _carry_resolutions  # noqa: E402


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Check the carry references of a directive's golden sidecar."
    )
    parser.add_argument("--directive", type=str, required=True, help="Path to the directive file")
    return parser.parse_args(argv)


def check_carry(directive_path: str) -> int:
    directive = Path(directive_path)
    if not directive.is_file():
        print(f"Error: Directive file not found: {directive_path}", file=sys.stderr)
        return 1
    golden = directive.parent / (directive.stem + ".golden.md")
    contract = directive.parent / (directive.stem + ".contract.md")
    if not golden.is_file():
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
                        f"  WARNING: item {number} is followed directly by an unindented "
                        "line, which is not carried"
                    )
    print(f"{references} reference(s) resolved, {warnings} warning(s).")
    return 0


def main(argv: list[str] | None = None) -> int:
    return check_carry(parse_arguments(argv).directive)


if __name__ == "__main__":
    sys.exit(main())
