"""Tests for the carry check CLI (``scripts/check_carry.py``)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import check_carry as cli

SCRIPT = Path(cli.__file__).resolve()

CONTRACT = """# Contract

## 4.3 Rules
(1) one
    continued
(2) two
(3) three

## 5 Five
(1) first
lazy unindented line
(2) second
"""


def _make(tmp_path, golden, contract=CONTRACT):
    directive = tmp_path / "d.md"
    directive.write_text("directive", encoding="utf-8")
    (tmp_path / "d.golden.md").write_text(golden, encoding="utf-8")
    if contract is not None:
        (tmp_path / "d.contract.md").write_text(contract, encoding="utf-8")
    return directive


def test_resolved_items_are_listed(tmp_path, capsys):
    golden = "1. **M1 - A.**\n2. **M2 - B.**\n   *Carry:* §4.3 (1), (3)\n"
    directive = _make(tmp_path, golden)
    assert cli.main(["--directive", str(directive)]) == 0
    captured = capsys.readouterr()
    assert captured.out == (
        "Golden bullet 2: §4.3 (1), (3)\n"
        "  item 1: 2 lines\n"
        "  item 3: 1 line\n"
        "1 reference(s) resolved, 0 warning(s).\n"
    )
    assert captured.err == ""


def test_lazy_item_warns_without_changing_the_exit(tmp_path, capsys):
    golden = "1. **M1 - A.**\n   *Carry:* §5 (1)\n"
    directive = _make(tmp_path, golden)
    assert cli.main(["--directive", str(directive)]) == 0
    captured = capsys.readouterr()
    assert captured.out == (
        "Golden bullet 1: §5 (1)\n"
        "  item 1: 1 line\n"
        "  WARNING: item 1 is followed directly by an unindented line, "
        "which is not carried\n"
        "1 reference(s) resolved, 1 warning(s).\n"
    )
    assert captured.err == ""


def test_unresolvable_reference_exits_one(tmp_path, capsys):
    golden = "1. **M1 - A.**\n   *Carry:* §9 (1)\n"
    directive = _make(tmp_path, golden)
    assert cli.main(["--directive", str(directive)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "Error: Golden bullet 1 carries an unresolvable reference '§9 (1)': "
        "the contract has no §9.\n"
    )


def test_no_carry_and_no_contract(tmp_path, capsys):
    directive = _make(tmp_path, "1. **M1 - A.**\n2. **M2 - B.**\n", contract=None)
    assert cli.main(["--directive", str(directive)]) == 0
    captured = capsys.readouterr()
    assert captured.out == "0 reference(s) resolved, 0 warning(s).\n"
    assert captured.err == ""


def test_missing_directive_and_missing_golden(tmp_path, capsys):
    missing = tmp_path / "nope.md"
    assert cli.main(["--directive", str(missing)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"Error: Directive file not found: {missing}\n"

    bare = tmp_path / "bare.md"
    bare.write_text("directive", encoding="utf-8")
    assert cli.main(["--directive", str(bare)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"Error: Golden sidecar not found: {tmp_path / 'bare.golden.md'}\n"


def test_bare_file_run_without_pythonpath(tmp_path):
    directive = _make(tmp_path, "1. **M1 - A.**\n", contract=None)
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--directive", str(directive)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "0 reference(s) resolved, 0 warning(s).\n"


def test_main_is_sync():
    import inspect

    assert not inspect.iscoroutinefunction(cli.main)
