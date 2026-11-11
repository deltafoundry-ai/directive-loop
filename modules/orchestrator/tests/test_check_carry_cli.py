"""Tests for the carry check CLI (``modules/orchestrator/scripts/check_carry.py``)."""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

ORCHESTRATOR_MODULE_DIR = Path(__file__).resolve().parents[1]
CHECK_CARRY_PATH = ORCHESTRATOR_MODULE_DIR / "scripts" / "check_carry.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_carry_under_test", CHECK_CARRY_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_carry_cli = _load()

GOLDEN = (
    "1. **M1 - First.** Nothing carried.\n"
    "2. **M2 - Second.** Carries text.\n"
    "   *Carry:* §4.3 (1), (3)\n"
)

CONTRACT = """# Contract

## 4.3 Section

(1) one
    continues
(2) two
(3) three
"""

LAZY_CONTRACT = """# Contract

## 4.3 Section

(1) one
(2) two
text right after
"""


def _write(tmp_path, golden=GOLDEN, contract=CONTRACT):
    directive = tmp_path / "d.md"
    directive.write_text("# Directive\n", encoding="utf-8")
    if golden is not None:
        (tmp_path / "d.golden.md").write_text(golden, encoding="utf-8")
    if contract is not None:
        (tmp_path / "d.contract.md").write_text(contract, encoding="utf-8")
    return directive


def test_property_1_resolved_reference_listing(tmp_path, capsys):
    directive = _write(tmp_path)
    assert check_carry_cli.main(["--directive", str(directive)]) == 0
    captured = capsys.readouterr()
    assert captured.out == (
        "Golden bullet 2: §4.3 (1), (3)\n"
        "  item 1: 2 lines\n"
        "  item 3: 1 line\n"
        "1 reference(s) resolved, 0 warning(s).\n"
    )
    assert captured.err == ""


def test_property_2_lazy_item_warns_without_failing(tmp_path, capsys):
    golden = "1. **M1 - X.** Body.\n   *Carry:* §4.3 (2)\n"
    directive = _write(tmp_path, golden=golden, contract=LAZY_CONTRACT)
    assert check_carry_cli.check_carry(str(directive)) == 0
    captured = capsys.readouterr()
    assert captured.out == (
        "Golden bullet 1: §4.3 (2)\n"
        "  item 2: 1 line\n"
        "  WARNING: item 2 is followed directly by an unindented line, which is not carried\n"
        "1 reference(s) resolved, 1 warning(s).\n"
    )
    assert captured.err == ""


def test_property_3_unresolvable_reference(tmp_path, capsys):
    golden = "1. **M1 - X.** Body.\n   *Carry:* §9 (1)\n"
    directive = _write(tmp_path, golden=golden)
    assert check_carry_cli.check_carry(str(directive)) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("Error: Golden bullet 1 ")
    assert captured.err == (
        "Error: Golden bullet 1 carries an unresolvable reference '§9 (1)': "
        "the contract has no §9.\n"
    )


def test_property_4_no_carry_and_no_contract(tmp_path, capsys):
    directive = _write(tmp_path, golden="1. **M1 - X.** Body.\n", contract=None)
    assert check_carry_cli.check_carry(str(directive)) == 0
    captured = capsys.readouterr()
    assert captured.out == "0 reference(s) resolved, 0 warning(s).\n"
    assert captured.err == ""


def test_property_5_missing_directive_then_missing_golden(tmp_path, capsys):
    missing = tmp_path / "gone.md"
    assert check_carry_cli.check_carry(str(missing)) == 1
    captured = capsys.readouterr()
    assert captured.err == f"Error: Directive file not found: {missing}\n"
    assert captured.out == ""

    directive = _write(tmp_path, golden=None)
    assert check_carry_cli.check_carry(str(directive)) == 1
    captured = capsys.readouterr()
    assert captured.err == f"Error: Golden sidecar not found: {tmp_path / 'd.golden.md'}\n"
    assert captured.out == ""


def test_property_6_bare_file_subprocess(tmp_path):
    directive = _write(tmp_path)
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    result = subprocess.run(
        [sys.executable, str(CHECK_CARRY_PATH), "--directive", str(directive)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.endswith("1 reference(s) resolved, 0 warning(s).\n")


def test_directive_argument_is_required():
    with pytest.raises(SystemExit):
        check_carry_cli.parse_arguments([])
