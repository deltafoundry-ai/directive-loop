"""Tests for ``scripts/check_carry.py``."""

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

import scripts.check_carry as check_carry_cli

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
SCRIPT = SCRIPTS_DIR / "check_carry.py"
S = "\N{SECTION SIGN}"
UMLAUT_LABEL = "Pr\N{LATIN SMALL LETTER U WITH DIAERESIS}fung"


def write_directive(root, golden=None, contract=None):
    """Write a directive and whichever sidecars are given; return its path."""
    directive = root / "d.md"
    directive.write_text("# D\n", encoding="utf-8")
    if golden is not None:
        (root / "d.golden.md").write_text(golden, encoding="utf-8")
    if contract is not None:
        (root / "d.contract.md").write_text(contract, encoding="utf-8")
    return str(directive)


def run(directive, capsys):
    code = check_carry_cli.main(["--directive", directive])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def run_bare(directive, root, **extra):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.update(extra)
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--directive", directive],
        cwd=root,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=10,
    )


def test_second_bullet_with_a_continuation_line(tmp_path, capsys):
    directive = write_directive(
        tmp_path,
        golden=f"1. First\n2. Second\n   *Carry:* {S}4.3 (1), (3)\n",
        contract="## 4.3 Rules\n\n(1) one\n    continued\n(2) two\n(3) three\n",
    )

    assert run(directive, capsys) == (
        0,
        f"Golden bullet 2: {S}4.3 (1), (3)\n"
        "  item 1: 2 lines\n"
        "  item 3: 1 line\n"
        "1 reference(s) resolved, 0 warning(s).\n",
        "",
    )


def test_lazy_item_warns_and_still_exits_zero(tmp_path, capsys):
    directive = write_directive(
        tmp_path,
        golden=f"1. First\n   *Carry:* {S}4.3 (1)\n",
        contract="## 4.3 Rules\n\n(1) one\nunindented\n",
    )

    assert run(directive, capsys) == (
        0,
        f"Golden bullet 1: {S}4.3 (1)\n"
        "  item 1: 1 line\n"
        "  WARNING: item 1 is followed directly by an unindented line, "
        "which is not carried\n"
        "1 reference(s) resolved, 1 warning(s).\n",
        "",
    )


def test_unresolvable_reference(tmp_path, capsys):
    directive = write_directive(
        tmp_path,
        # The first reference resolves: nothing of it may reach stdout.
        golden=f"1. First\n   *Carry:* {S}4.3 (1); {S}4.3 (9)\n",
        contract="## 4.3 Rules\n\n(1) one\n",
    )

    assert run(directive, capsys) == (
        1,
        "",
        "Error: Golden bullet 1 carries an unresolvable reference "
        f"'{S}4.3 (9)': no item 9 there.\n",
    )


def test_no_carry_line_and_no_contract(tmp_path, capsys):
    directive = write_directive(tmp_path, golden="1. First\n")

    assert run(directive, capsys) == (
        0,
        "0 reference(s) resolved, 0 warning(s).\n",
        "",
    )


def test_missing_directive_then_missing_golden(tmp_path, capsys):
    missing = str(tmp_path / "missing.md")

    assert run(missing, capsys) == (
        1,
        "",
        f"Error: Directive file not found: {missing}\n",
    )

    directive = write_directive(tmp_path)

    assert run(directive, capsys) == (
        1,
        "",
        f"Error: Golden sidecar not found: {tmp_path / 'd.golden.md'}\n",
    )


def test_bare_file_run_without_pythonpath(tmp_path):
    directive = write_directive(tmp_path, golden="1. First\n")

    result = run_bare(directive, tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == "0 reference(s) resolved, 0 warning(s).\n"


def test_sidecars_are_read_as_utf8(tmp_path):
    directive = write_directive(
        tmp_path,
        golden=f"1. First\n   *Carry:* {S}4.3 [{UMLAUT_LABEL}] 1\n",
        contract=f"## 4.3 Rules\n\n- **{UMLAUT_LABEL}** lead\n  1. a\n",
    )

    # An ASCII locale, so a read that leaves the encoding to it fails.
    result = run_bare(
        directive,
        tmp_path,
        LC_ALL="C",
        PYTHONUTF8="0",
        PYTHONCOERCECLOCALE="0",
        PYTHONIOENCODING="utf-8",
    )

    assert result.returncode == 0, result.stderr
    assert f"Golden bullet 1: {S}4.3 [{UMLAUT_LABEL}] 1\n" in result.stdout


def test_bullets_print_in_ordinal_order(tmp_path, capsys):
    directive = write_directive(
        tmp_path,
        golden=(
            f"2. Second\n   *Carry:* {S}4.3 (2)\n1. First\n   *Carry:* {S}4.3 (1)\n"
        ),
        contract="## 4.3 Rules\n\n(1) one\n(2) two\n",
    )

    assert run(directive, capsys) == (
        0,
        f"Golden bullet 1: {S}4.3 (1)\n"
        "  item 1: 1 line\n"
        f"Golden bullet 2: {S}4.3 (2)\n"
        "  item 2: 1 line\n"
        "2 reference(s) resolved, 0 warning(s).\n",
        "",
    )


def test_directive_is_required():
    with pytest.raises(SystemExit) as exit_info:
        check_carry_cli.parse_arguments([])

    assert exit_info.value.code == 2


def test_path_inserts_match_plan_and_precede_the_app_import():
    def top_level(name):
        tree = ast.parse((SCRIPTS_DIR / name).read_text(encoding="utf-8"))
        return [ast.unparse(node) for node in tree.body]

    def inserts(statements):
        return [s for s in statements if s.startswith("sys.path.insert(")]

    statements = top_level("check_carry.py")
    app_import = statements.index(
        "from app.core.agents.engineering import _carry_resolutions"
    )

    assert len(inserts(statements)) == 2
    assert inserts(statements) == inserts(top_level("plan.py"))
    assert all(statements.index(s) < app_import for s in inserts(statements))
