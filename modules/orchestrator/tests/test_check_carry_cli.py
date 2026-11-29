"""Tests for the carry check CLI (``scripts/check_carry.py``)."""
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

import app.core.agents.engineering as engineering
import scripts.check_carry as carry_cli

CHECK_CARRY_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_carry.py"

TWO_BULLET_GOLDEN = """# Golden

1. **M1 - First.** Build the first part.
2. **M2 - Second.** Build the second part.
   *Carry:* §4.3 (1), (3)
"""

MULTI_ITEM_CONTRACT = """# Contract

## 4.3 Items

(1) First item.
    Its indented continuation.
(2) Second item.
(3) Third item.
"""

ONE_REF_GOLDEN = """# Golden

1. **M1 - Only.** Build it.
   *Carry:* §4.3 (1)
"""

LAZY_CONTRACT = """# Contract

## 4.3 Items

(1) First item.
an unindented lazy line.
"""

BLANK_SEPARATED_CONTRACT = """# Contract

## 4.3 Items

(1) First item.

an unindented line after a blank.
"""


def _write_directive(
    tmp_path: Path, golden: str | None, contract: str | None, stem: str = "SD_Test"
) -> Path:
    directive = tmp_path / f"{stem}.md"
    directive.write_text("# Directive\n", encoding="utf-8")
    if golden is not None:
        (tmp_path / f"{stem}.golden.md").write_text(golden, encoding="utf-8")
    if contract is not None:
        (tmp_path / f"{stem}.contract.md").write_text(contract, encoding="utf-8")
    return directive


class TestParseArguments:
    def test_directive(self) -> None:
        assert carry_cli.parse_arguments(["--directive", "x.md"]).directive == "x.md"

    def test_directive_required(self, capsys: pytest.CaptureFixture) -> None:
        with pytest.raises(SystemExit) as excinfo:
            carry_cli.parse_arguments([])
        assert excinfo.value.code == 2
        assert "--directive" in capsys.readouterr().err


class TestCheckCarry:
    def test_multi_item_reference_resolves(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        directive = _write_directive(tmp_path, TWO_BULLET_GOLDEN, MULTI_ITEM_CONTRACT)
        assert carry_cli.main(["--directive", str(directive)]) == 0
        captured = capsys.readouterr()
        assert captured.out == (
            "Golden bullet 2: §4.3 (1), (3)\n"
            "  item 1: 2 lines\n"
            "  item 3: 1 line\n"
            "1 reference(s) resolved, 0 warning(s).\n"
        )
        assert captured.err == ""

    def test_lazy_item_warns_and_exits_zero(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        directive = _write_directive(tmp_path, ONE_REF_GOLDEN, LAZY_CONTRACT)
        assert carry_cli.check_carry(str(directive)) == 0
        captured = capsys.readouterr()
        assert captured.out == (
            "Golden bullet 1: §4.3 (1)\n"
            "  item 1: 1 line\n"
            "  WARNING: item 1 is followed directly by an unindented line, which is not carried\n"
            "1 reference(s) resolved, 1 warning(s).\n"
        )
        assert captured.err == ""

    def test_blank_separated_item_does_not_warn(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        directive = _write_directive(tmp_path, ONE_REF_GOLDEN, BLANK_SEPARATED_CONTRACT)
        assert carry_cli.check_carry(str(directive)) == 0
        out = capsys.readouterr().out
        assert "WARNING" not in out
        assert out.endswith("1 reference(s) resolved, 0 warning(s).\n")

    def test_unresolvable_reference_exits_one(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        golden = ONE_REF_GOLDEN.replace("§4.3 (1)", "§9.9 (1)")
        directive = _write_directive(tmp_path, golden, MULTI_ITEM_CONTRACT)
        with pytest.raises(RuntimeError) as excinfo:
            engineering._carry_resolutions(golden, MULTI_ITEM_CONTRACT)

        assert carry_cli.check_carry(str(directive)) == 1
        captured = capsys.readouterr()
        assert captured.err == f"Error: {excinfo.value}\n"
        assert captured.err.startswith("Error: Golden bullet 1 ")
        assert captured.out == ""

    def test_golden_without_carry_and_no_contract(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        directive = _write_directive(tmp_path, "# Golden\n\n1. **M1 - Only.** Build it.\n", None)
        assert carry_cli.check_carry(str(directive)) == 0
        captured = capsys.readouterr()
        assert captured.out == "0 reference(s) resolved, 0 warning(s).\n"
        assert captured.err == ""

    def test_missing_directive(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        missing = str(tmp_path / "missing.md")
        assert carry_cli.check_carry(missing) == 1
        captured = capsys.readouterr()
        assert captured.err == f"Error: Directive file not found: {missing}\n"
        assert captured.out == ""

    def test_missing_golden_sidecar(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        directive = _write_directive(tmp_path, None, MULTI_ITEM_CONTRACT)
        assert carry_cli.check_carry(str(directive)) == 1
        captured = capsys.readouterr()
        assert captured.err == f"Error: Golden sidecar not found: {tmp_path / 'SD_Test.golden.md'}\n"
        assert captured.out == ""

    def test_reports_what_carry_resolutions_returns(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        directive = _write_directive(tmp_path, "no carry lines here\n", "contract text\n")
        resolver = Mock(return_value={3: [("§7 (2)", "text", [(2, 4, False)])], 1: []})
        monkeypatch.setattr(carry_cli, "_carry_resolutions", resolver)
        assert carry_cli.check_carry(str(directive)) == 0
        resolver.assert_called_once_with("no carry lines here\n", "contract text\n")
        assert capsys.readouterr().out == (
            "Golden bullet 3: §7 (2)\n"
            "  item 2: 4 lines\n"
            "1 reference(s) resolved, 0 warning(s).\n"
        )

    def test_bare_file_subprocess_without_pythonpath(self, tmp_path: Path) -> None:
        directive = _write_directive(tmp_path, TWO_BULLET_GOLDEN, MULTI_ITEM_CONTRACT)
        env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
        result = subprocess.run(
            [sys.executable, str(CHECK_CARRY_SCRIPT), "--directive", str(directive)],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.endswith("1 reference(s) resolved, 0 warning(s).\n")
