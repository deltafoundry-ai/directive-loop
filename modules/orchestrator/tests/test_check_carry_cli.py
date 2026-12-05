"""Tests for the carry check CLI (scripts/check_carry.py)."""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_carry.py"

_spec = importlib.util.spec_from_file_location("check_carry_under_test", SCRIPT)
assert _spec is not None and _spec.loader is not None
check_carry_cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_carry_cli)

CONTRACT = "## 4.3 Things\n\n(1) first\n    continued\n(2) second\n(3) third\n"
GOLDEN = "1. **M1 - A.**\n   plain\n2. **M2 - B.**\n   *Carry:* §4.3 (1), (3)\n"


def _make(tmp_path: Path, golden: str | None, contract: str | None) -> Path:
    directive = tmp_path / "d.md"
    directive.write_text("# Directive\n", encoding="utf-8")
    if golden is not None:
        (tmp_path / "d.golden.md").write_text(golden, encoding="utf-8")
    if contract is not None:
        (tmp_path / "d.contract.md").write_text(contract, encoding="utf-8")
    return directive


def _run(capsys, directive: Path):
    code = check_carry_cli.main(["--directive", str(directive)])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_standard_resolution_output(tmp_path, capsys):
    directive = _make(tmp_path, GOLDEN, CONTRACT)
    code, out, err = _run(capsys, directive)
    assert code == 0
    assert out == (
        "Golden bullet 2: §4.3 (1), (3)\n"
        "  item 1: 2 lines\n"
        "  item 3: 1 line\n"
        "1 reference(s) resolved, 0 warning(s).\n"
    )
    assert err == ""


def test_lazy_item_warns_and_exits_zero(tmp_path, capsys):
    contract = "## 4.3 Things\n\n(1) first\nunindented follower\n"
    golden = "1. **M1 - A.**\n   *Carry:* §4.3 (1)\n"
    directive = _make(tmp_path, golden, contract)
    code, out, err = _run(capsys, directive)
    assert code == 0
    assert out == (
        "Golden bullet 1: §4.3 (1)\n"
        "  item 1: 1 line\n"
        "  WARNING: item 1 is followed directly by an unindented line, which is not carried\n"
        "1 reference(s) resolved, 1 warning(s).\n"
    )
    assert err == ""


def test_unresolvable_reference_exits_one(tmp_path, capsys):
    golden = "1. **M1 - A.**\n   *Carry:* §4.3 (9)\n"
    directive = _make(tmp_path, golden, CONTRACT)
    code, out, err = _run(capsys, directive)
    assert code == 1
    assert out == ""
    assert err.startswith("Error: Golden bullet 1 ")
    assert err.endswith("\n") and err.count("\n") == 1
    assert "no item 9 there" in err


def test_no_carry_and_no_contract(tmp_path, capsys):
    directive = _make(tmp_path, "1. **M1 - A.**\n   plain\n", None)
    code, out, err = _run(capsys, directive)
    assert code == 0
    assert out == "0 reference(s) resolved, 0 warning(s).\n"
    assert err == ""


def test_missing_directive(tmp_path, capsys):
    missing = tmp_path / "nope.md"
    code, out, err = _run(capsys, missing)
    assert code == 1
    assert out == ""
    assert err == f"Error: Directive file not found: {missing}\n"


def test_directory_is_a_missing_directive(tmp_path, capsys):
    code, out, err = _run(capsys, tmp_path)
    assert code == 1 and out == ""
    assert err == f"Error: Directive file not found: {tmp_path}\n"


def test_missing_golden(tmp_path, capsys):
    directive = _make(tmp_path, None, CONTRACT)
    code, out, err = _run(capsys, directive)
    assert code == 1
    assert out == ""
    assert err == f"Error: Golden sidecar not found: {tmp_path / 'd.golden.md'}\n"


def test_directive_required():
    with pytest.raises(SystemExit) as info:
        check_carry_cli.parse_arguments([])
    assert info.value.code == 2


def test_bare_file_subprocess_without_pythonpath(tmp_path):
    directive = _make(tmp_path, GOLDEN, CONTRACT)
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--directive", str(directive)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert "1 reference(s) resolved, 0 warning(s)." in proc.stdout
