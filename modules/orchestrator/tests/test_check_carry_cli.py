"""Tests for the carry check CLI (`scripts/check_carry.py`, §4.6)."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

import scripts.check_carry as check_carry_cli
from app.core.agents import engineering

SCRIPT = Path(check_carry_cli.__file__).resolve()

CONTRACT = """\
## 4.3 Items
Intro line.

(1) first
    continued
(2) second
(3) third
"""

GOLDEN = "1. One.\n2. Two.\n   *Carry:* §4.3 (1), (3)\n"


def _directive(tmp_path, golden=GOLDEN, contract=CONTRACT, name="d"):
    directive = tmp_path / f"{name}.md"
    directive.write_text("directive", encoding="utf-8")
    if golden is not None:
        (tmp_path / f"{name}.golden.md").write_text(golden, encoding="utf-8")
    if contract is not None:
        (tmp_path / f"{name}.contract.md").write_text(contract, encoding="utf-8")
    return directive


def _run(directive, capsys):
    code = check_carry_cli.main(["--directive", str(directive)])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_reports_references_and_line_counts(tmp_path, capsys):
    code, out, err = _run(_directive(tmp_path), capsys)
    assert code == 0
    assert out.splitlines() == [
        "Golden bullet 2: §4.3 (1), (3)",
        "  item 1: 2 lines",
        "  item 3: 1 line",
        "1 reference(s) resolved, 0 warning(s).",
    ]
    assert out.endswith("\n")
    assert err == ""


def test_lazy_item_prints_a_warning_and_exits_0(tmp_path, capsys):
    contract = "## 4.3 Items\n(1) first\n(2) second\nplain\n"
    golden = "1. One.\n   *Carry:* §4.3 (2)\n"
    code, out, err = _run(_directive(tmp_path, golden, contract), capsys)
    assert code == 0
    assert out.splitlines() == [
        "Golden bullet 1: §4.3 (2)",
        "  item 2: 1 line",
        "  WARNING: item 2 is followed directly by an unindented line, which is not carried",
        "1 reference(s) resolved, 1 warning(s).",
    ]
    assert err == ""


def test_unresolvable_reference_exits_1(tmp_path, capsys):
    golden = "1. One.\n   *Carry:* §99 1\n"
    directive = _directive(tmp_path, golden, CONTRACT)
    with pytest.raises(RuntimeError) as ei:
        engineering._carry_resolutions(golden, CONTRACT)
    code, out, err = _run(directive, capsys)
    assert code == 1
    assert err == f"Error: {ei.value}\n"
    assert err.startswith("Error: Golden bullet 1")
    assert out == ""


def test_no_carry_and_no_contract(tmp_path, capsys):
    code, out, err = _run(_directive(tmp_path, "1. One.\n", None), capsys)
    assert code == 0
    assert out == "0 reference(s) resolved, 0 warning(s).\n"
    assert err == ""


def test_missing_directive_and_missing_golden(tmp_path, capsys):
    missing = tmp_path / "nope.md"
    code, out, err = _run(missing, capsys)
    assert (code, out) == (1, "")
    assert err == f"Error: Directive file not found: {missing}\n"

    directive = _directive(tmp_path, None, None)
    code, out, err = _run(directive, capsys)
    assert (code, out) == (1, "")
    assert err == f"Error: Golden sidecar not found: {tmp_path / 'd.golden.md'}\n"


def test_a_directory_is_a_missing_directive(tmp_path, capsys):
    code, out, err = _run(tmp_path, capsys)
    assert (code, out) == (1, "")
    assert err == f"Error: Directive file not found: {tmp_path}\n"


def test_main_is_sync_and_parse_requires_directive():
    import inspect

    assert not inspect.iscoroutinefunction(check_carry_cli.main)
    with pytest.raises(SystemExit) as ei:
        check_carry_cli.parse_arguments([])
    assert ei.value.code == 2


def test_bare_file_without_pythonpath(tmp_path):
    directive = _directive(tmp_path)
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
    assert result.stdout.endswith("1 reference(s) resolved, 0 warning(s).\n")
