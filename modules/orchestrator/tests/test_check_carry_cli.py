"""Tests for scripts/check_carry.py (Carry Check CLI, §4.6)."""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

CHECK_CARRY_PY = Path(__file__).resolve().parents[1] / "scripts" / "check_carry.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_carry_cli", CHECK_CARRY_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_carry_cli = _load()


def _write(tmp_path, golden=None, contract=None):
    directive = tmp_path / "d.md"
    directive.write_text("# D\n", encoding="utf-8")
    if golden is not None:
        (tmp_path / "d.golden.md").write_text(golden, encoding="utf-8")
    if contract is not None:
        (tmp_path / "d.contract.md").write_text(contract, encoding="utf-8")
    return directive


CONTRACT = "## 4.3 Things\n\n1. first\n   continued\n2. second\n3. third\n"


def test_resolved_items_and_line_counts(tmp_path, capsys):
    golden = "1. First bullet\n2. Second bullet\n   *Carry:* \N{SECTION SIGN}4.3 (1), (3)\n"
    contract = "## 4.3 Things\n\n(1) first\n    continued\n(2) second\n(3) third\n"
    directive = _write(tmp_path, golden, contract)
    assert check_carry_cli.main(["--directive", str(directive)]) == 0
    captured = capsys.readouterr()
    assert captured.out == (
        "Golden bullet 2: \N{SECTION SIGN}4.3 (1), (3)\n"
        "  item 1: 2 lines\n"
        "  item 3: 1 line\n"
        "1 reference(s) resolved, 0 warning(s).\n"
    )
    assert captured.err == ""


def test_lazy_item_warns_and_exits_zero(tmp_path, capsys):
    golden = "1. B\n   *Carry:* \N{SECTION SIGN}4.3 1\n"
    contract = "## 4.3 Things\n\n1. item one\nunindented line\n"
    directive = _write(tmp_path, golden, contract)
    assert check_carry_cli.main(["--directive", str(directive)]) == 0
    out = capsys.readouterr().out
    assert out == (
        "Golden bullet 1: \N{SECTION SIGN}4.3 1\n"
        "  item 1: 1 line\n"
        "  WARNING: item 1 is followed directly by an unindented line, which is not carried\n"
        "1 reference(s) resolved, 1 warning(s).\n"
    )


def test_unresolvable_reference_exits_one(tmp_path, capsys):
    golden = "1. B\n   *Carry:* \N{SECTION SIGN}9 1\n"
    directive = _write(tmp_path, golden, CONTRACT)
    assert check_carry_cli.main(["--directive", str(directive)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        "Error: Golden bullet 1 carries an unresolvable reference '\N{SECTION SIGN}9 1': "
        "the contract has no \N{SECTION SIGN}9.\n"
    )


def test_no_carry_no_contract(tmp_path, capsys):
    directive = _write(tmp_path, "1. Plain bullet\n")
    assert check_carry_cli.main(["--directive", str(directive)]) == 0
    assert capsys.readouterr().out == "0 reference(s) resolved, 0 warning(s).\n"


def test_missing_directive(tmp_path, capsys):
    missing = tmp_path / "nope.md"
    assert check_carry_cli.check_carry(str(missing)) == 1
    captured = capsys.readouterr()
    assert captured.err == f"Error: Directive file not found: {missing}\n"
    assert captured.out == ""


def test_missing_golden(tmp_path, capsys):
    directive = _write(tmp_path)
    assert check_carry_cli.check_carry(str(directive)) == 1
    captured = capsys.readouterr()
    assert captured.err == f"Error: Golden sidecar not found: {tmp_path / 'd.golden.md'}\n"
    assert captured.out == ""


def test_directive_required(capsys):
    with pytest.raises(SystemExit) as exc:
        check_carry_cli.parse_arguments([])
    assert exc.value.code == 2
    assert "--directive" in capsys.readouterr().err


def test_bare_file_subprocess_without_pythonpath(tmp_path):
    directive = _write(tmp_path, "1. Plain bullet\n")
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, str(CHECK_CARRY_PY), "--directive", str(directive)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "0 reference(s) resolved, 0 warning(s).\n"


def test_sidecars_read_as_utf8(tmp_path, capsys):
    golden = "1. Bullet\n   *Carry:* \N{SECTION SIGN}4.3 [Pr\N{LATIN SMALL LETTER U WITH DIAERESIS}fung] 1\n"
    contract = "## 4.3 Checks\n\n- **Pr\N{LATIN SMALL LETTER U WITH DIAERESIS}fung** lead\n  1. a\n"
    directive = _write(tmp_path, golden, contract)
    assert check_carry_cli.main(["--directive", str(directive)]) == 0
    assert "Golden bullet 1: \N{SECTION SIGN}4.3 [Pr\N{LATIN SMALL LETTER U WITH DIAERESIS}fung] 1" in capsys.readouterr().out
