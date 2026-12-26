"""Tests for the carry check CLI."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

import scripts.check_carry as check_carry_cli

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_carry.py"

CONTRACT = (
    "## 4.3 Things\n"
    "(1) first\n"
    "    continued\n"
    "(2) second\n"
    "(3) third\n"
)
GOLDEN_SECOND = "1. first bullet\n2. second bullet\n   *Carry:* §4.3 (1), (3)\n"


def _write(tmp_path: Path, golden: str | None, contract: str | None) -> Path:
    directive = tmp_path / "d.md"
    directive.write_text("# Directive\n", encoding="utf-8")
    if golden is not None:
        (tmp_path / "d.golden.md").write_text(golden, encoding="utf-8")
    if contract is not None:
        (tmp_path / "d.contract.md").write_text(contract, encoding="utf-8")
    return directive


def test_multi_and_single_line_items(tmp_path, capsys):
    directive = _write(tmp_path, GOLDEN_SECOND, CONTRACT)
    code = check_carry_cli.main(["--directive", str(directive)])
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out == (
        "Golden bullet 2: §4.3 (1), (3)\n"
        "  item 1: 2 lines\n"
        "  item 3: 1 line\n"
        "1 reference(s) resolved, 0 warning(s).\n"
    )
    assert captured.err == ""


def test_lazy_item_warns_but_exits_zero(tmp_path, capsys):
    contract = "## 4.3 Things\n(1) first\nunindented prose\n"
    directive = _write(tmp_path, "1. b\n   *Carry:* §4.3 (1)\n", contract)
    code = check_carry_cli.check_carry(str(directive))
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out == (
        "Golden bullet 1: §4.3 (1)\n"
        "  item 1: 1 line\n"
        "  WARNING: item 1 is followed directly by an unindented line, which is not carried\n"
        "1 reference(s) resolved, 1 warning(s).\n"
    )


def test_unresolvable_reference_exits_one(tmp_path, capsys):
    directive = _write(tmp_path, "1. b\n   *Carry:* §9.9 (1)\n", CONTRACT)
    code = check_carry_cli.check_carry(str(directive))
    captured = capsys.readouterr()
    assert code == 1
    assert captured.out == ""
    assert captured.err.startswith("Error: Golden bullet 1 ")
    assert captured.err.endswith("\n")
    assert captured.err.count("\n") == 1


def test_no_carry_lines_and_no_contract(tmp_path, capsys):
    directive = _write(tmp_path, "1. plain bullet\n", None)
    code = check_carry_cli.check_carry(str(directive))
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out == "0 reference(s) resolved, 0 warning(s).\n"


def test_missing_directive_and_missing_golden(tmp_path, capsys):
    missing = tmp_path / "nope.md"
    assert check_carry_cli.check_carry(str(missing)) == 1
    captured = capsys.readouterr()
    assert captured.err == f"Error: Directive file not found: {missing}\n"
    assert captured.out == ""

    directive = _write(tmp_path, None, None)
    assert check_carry_cli.check_carry(str(directive)) == 1
    captured = capsys.readouterr()
    assert captured.err == f"Error: Golden sidecar not found: {tmp_path / 'd.golden.md'}\n"
    assert captured.out == ""


def test_directory_is_a_missing_directive(tmp_path, capsys):
    assert check_carry_cli.check_carry(str(tmp_path)) == 1
    assert capsys.readouterr().err == f"Error: Directive file not found: {tmp_path}\n"


def test_bare_file_subprocess_without_pythonpath(tmp_path):
    directive = _write(tmp_path, "1. plain\n", None)
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--directive", str(directive)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "0 reference(s) resolved, 0 warning(s).\n"


def test_utf8_sidecars(tmp_path, capsys):
    golden = "1. b\n   *Carry:* §4.3 [Prüfung] 1\n"
    contract = "## 4.3 X\n- **Prüfung** lead\n  1. a\n"
    directive = _write(tmp_path, golden, contract)
    code = check_carry_cli.check_carry(str(directive))
    captured = capsys.readouterr()
    assert code == 0
    assert "Golden bullet 1: §4.3 [Prüfung] 1\n" in captured.out


def test_parse_arguments_requires_directive():
    with pytest.raises(SystemExit) as exc:
        check_carry_cli.parse_arguments([])
    assert exc.value.code == 2
