"""Carry check CLI tests."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

import scripts.check_carry as check_carry_cli
from app.core.agents.engineering import _carry_resolutions

CHECK_CARRY_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_carry.py"

SECTION = "\N{SECTION SIGN}"
UMLAUT_LABEL = "Pr\N{LATIN SMALL LETTER U WITH DIAERESIS}fung"

CONTRACT = f"""# Contract

### 4.3 Things

(1) first item
    continued on a second line
(2) second item
(3) third item
"""


def _golden(*bullets: tuple[int, str | None]) -> str:
    """One bullet per `(ordinal, carry)`, in the order given."""
    lines = []
    for ordinal, carry in bullets:
        lines.append(f"{ordinal}. **M{ordinal} - Title**: scope.")
        if carry:
            lines.append(f"   *Carry:* {carry}")
    return "\n".join(lines) + "\n"


def _write(tmp_path: Path, golden: str | None, contract: str | None) -> str:
    directive = tmp_path / "directive.md"
    directive.write_text("# Directive\n", encoding="utf-8")
    if golden is not None:
        (tmp_path / "directive.golden.md").write_text(golden, encoding="utf-8")
    if contract is not None:
        (tmp_path / "directive.contract.md").write_text(contract, encoding="utf-8")
    return str(directive)


def _run_script(tmp_path: Path, directive: str, **env_overrides: str):
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env.update(env_overrides)
    return subprocess.run(
        [sys.executable, str(CHECK_CARRY_SCRIPT), "--directive", directive],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=15,
    )


def test_resolved_items_and_their_line_counts(tmp_path, capsys):
    directive = _write(
        tmp_path, _golden((1, None), (2, f"{SECTION}4.3 (1), (3)")), CONTRACT
    )

    assert check_carry_cli.main(["--directive", directive]) == 0

    captured = capsys.readouterr()
    assert captured.out == (
        f"Golden bullet 2: {SECTION}4.3 (1), (3)\n"
        "  item 1: 2 lines\n"
        "  item 3: 1 line\n"
        "1 reference(s) resolved, 0 warning(s).\n"
    )
    assert captured.err == ""


def test_lazy_item_warns_and_passes(tmp_path, capsys):
    contract = "### 4.3 Things\n\n(1) first item\nplain unindented line\n"
    directive = _write(tmp_path, _golden((1, f"{SECTION}4.3 (1)")), contract)

    assert check_carry_cli.check_carry(directive) == 0

    assert capsys.readouterr().out == (
        f"Golden bullet 1: {SECTION}4.3 (1)\n"
        "  item 1: 1 line\n"
        "  WARNING: item 1 is followed directly by an unindented line, "
        "which is not carried\n"
        "1 reference(s) resolved, 1 warning(s).\n"
    )


def test_unresolvable_reference_fails_with_no_output(tmp_path, capsys):
    golden = _golden((1, f"{SECTION}4.3 (1)"), (2, f"{SECTION}9.9 1"))
    directive = _write(tmp_path, golden, CONTRACT)
    with pytest.raises(RuntimeError) as engine_error:
        _carry_resolutions(golden, CONTRACT)

    assert check_carry_cli.check_carry(directive) == 1

    captured = capsys.readouterr()
    assert str(engine_error.value).startswith("Golden bullet 2 ")
    assert captured.err == f"Error: {engine_error.value}\n"
    assert captured.out == ""


def test_no_carry_lines_and_no_contract_passes(tmp_path, capsys):
    directive = _write(tmp_path, _golden((1, None)), None)

    assert check_carry_cli.check_carry(directive) == 0

    assert capsys.readouterr().out == "0 reference(s) resolved, 0 warning(s).\n"


def test_missing_directive_then_missing_golden(tmp_path, capsys):
    absent = str(tmp_path / "absent.md")
    assert check_carry_cli.check_carry(absent) == 1
    captured = capsys.readouterr()
    assert captured.err == f"Error: Directive file not found: {absent}\n"
    assert captured.out == ""

    directive = _write(tmp_path, None, CONTRACT)
    assert check_carry_cli.check_carry(directive) == 1
    captured = capsys.readouterr()
    golden = tmp_path / "directive.golden.md"
    assert captured.err == f"Error: Golden sidecar not found: {golden}\n"
    assert captured.out == ""


def test_bare_file_run_without_pythonpath(tmp_path):
    directive = _write(tmp_path, _golden((1, f"{SECTION}4.3 (2)")), CONTRACT)

    result = _run_script(tmp_path, directive)

    assert result.returncode == 0, result.stderr
    assert "1 reference(s) resolved, 0 warning(s).\n" in result.stdout


def test_sidecars_are_read_as_utf8(tmp_path):
    contract = f"### 4.3 Checks\n\n- **{UMLAUT_LABEL}** lead\n  1. a\n"
    reference = f"{SECTION}4.3 [{UMLAUT_LABEL}] 1"
    directive = _write(tmp_path, _golden((1, reference)), contract)

    # An ASCII locale, so a read without an explicit encoding fails.
    result = _run_script(
        tmp_path,
        directive,
        LC_ALL="POSIX",
        PYTHONUTF8="0",
        PYTHONCOERCECLOCALE="0",
        PYTHONIOENCODING="utf-8",
    )

    assert result.returncode == 0, result.stderr
    assert f"Golden bullet 1: {reference}\n" in result.stdout


def test_bullets_print_in_integer_ordinal_order(tmp_path, capsys):
    reference = f"{SECTION}4.3 (2)"
    golden = _golden((10, reference), (2, reference), (1, reference))
    directive = _write(tmp_path, golden, CONTRACT)

    assert check_carry_cli.check_carry(directive) == 0

    headings = [
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("Golden bullet")
    ]
    assert headings == [f"Golden bullet {n}: {reference}" for n in (1, 2, 10)]


def test_directive_flag_is_required():
    with pytest.raises(SystemExit) as exit_info:
        check_carry_cli.parse_arguments([])

    assert exit_info.value.code == 2
