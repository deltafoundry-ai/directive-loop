"""Tests for the carry check CLI."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

import scripts.check_carry as check_carry_cli

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_carry.py"
SECTION = "\N{SECTION SIGN}"

CONTRACT = f"""# Contract

## {SECTION}4 Components

### 4.3 Items

(1) The first item,
    continued on a second line.
(2) The second item.
(3) The third item.
"""

GOLDEN = f"""# Golden

1. **M1 - First**: nothing carried.

2. **M2 - Second**: carries two items.
    *Carry:* {SECTION}4.3 (1), (3)
"""


def _write(tmp_path, golden=None, contract=None) -> Path:
    directive = tmp_path / "directive.md"
    directive.write_text("# Directive\n", encoding="utf-8")
    if golden is not None:
        (tmp_path / "directive.golden.md").write_text(golden, encoding="utf-8")
    if contract is not None:
        (tmp_path / "directive.contract.md").write_text(contract, encoding="utf-8")
    return directive


def _run(directive, capsys):
    code = check_carry_cli.main(["--directive", str(directive)])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_directive_is_required(capsys):
    with pytest.raises(SystemExit) as exit_info:
        check_carry_cli.parse_arguments([])

    assert exit_info.value.code == 2


def test_multi_line_items_are_reported(tmp_path, capsys):
    directive = _write(tmp_path, GOLDEN, CONTRACT)

    code, out, err = _run(directive, capsys)

    assert code == 0
    assert out == (
        f"Golden bullet 2: {SECTION}4.3 (1), (3)\n"
        "  item 1: 2 lines\n"
        "  item 3: 1 line\n"
        "1 reference(s) resolved, 0 warning(s).\n"
    )
    assert err == ""


def test_lazy_item_warns_without_failing(tmp_path, capsys):
    contract = "### 4.3 Items\n\n(1) The first item,\ncut off here.\n"
    golden = f"1. **M1**: carries.\n    *Carry:* {SECTION}4.3 (1)\n"
    directive = _write(tmp_path, golden, contract)

    code, out, err = _run(directive, capsys)

    assert code == 0
    assert out == (
        f"Golden bullet 1: {SECTION}4.3 (1)\n"
        "  item 1: 1 line\n"
        "  WARNING: item 1 is followed directly by an unindented line, "
        "which is not carried\n"
        "1 reference(s) resolved, 1 warning(s).\n"
    )
    assert err == ""


def test_unresolvable_reference_fails_with_no_stdout(tmp_path, capsys):
    golden = f"1. **M1**: carries.\n    *Carry:* {SECTION}4.3 (9)\n"
    directive = _write(tmp_path, golden, CONTRACT)

    code, out, err = _run(directive, capsys)

    assert code == 1
    assert err == (
        "Error: Golden bullet 1 carries an unresolvable reference "
        f"'{SECTION}4.3 (9)': no item 9 there.\n"
    )
    assert out == ""


def test_golden_without_carry_lines_needs_no_contract(tmp_path, capsys):
    directive = _write(tmp_path, "1. **M1**: nothing carried.\n")

    code, out, err = _run(directive, capsys)

    assert code == 0
    assert out == "0 reference(s) resolved, 0 warning(s).\n"
    assert err == ""


def test_missing_directive_then_missing_golden(tmp_path, capsys):
    missing = tmp_path / "missing.md"

    code, out, err = _run(missing, capsys)

    assert code == 1
    assert err == f"Error: Directive file not found: {missing}\n"
    assert out == ""

    directive = _write(tmp_path)

    code, out, err = _run(directive, capsys)

    assert code == 1
    assert err == (
        f"Error: Golden sidecar not found: {tmp_path / 'directive.golden.md'}\n"
    )
    assert out == ""


def test_bare_file_execution(tmp_path):
    directive = _write(tmp_path, GOLDEN, CONTRACT)
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--directive", str(directive)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert result.returncode == 0, result.stderr
    assert "1 reference(s) resolved, 0 warning(s).\n" in result.stdout
