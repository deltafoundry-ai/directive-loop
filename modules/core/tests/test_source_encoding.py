from pathlib import Path

REPLACEMENT = "\N{REPLACEMENT CHARACTER}"


def find_modules_dir(start: Path) -> Path:
    for ancestor in Path(start).resolve().parents:
        if ancestor.name == "modules":
            return ancestor
    raise AssertionError(f"no ancestor named 'modules' above {start}")


def scan_for_replacement_char(modules_dir: Path) -> tuple[int, list[str]]:
    """Return (files read, findings) for every *.py under modules_dir."""
    files_read = 0
    findings: list[str] = []
    base = modules_dir.parent
    for path in sorted(modules_dir.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        files_read += 1
        for lineno, line in enumerate(text.splitlines(), start=1):
            if REPLACEMENT in line:
                findings.append(f"{path.relative_to(base).as_posix()}:{lineno}")
    return files_read, findings


def test_no_replacement_character_in_modules_sources():
    modules_dir = find_modules_dir(Path(__file__))
    files_read, findings = scan_for_replacement_char(modules_dir)
    assert files_read >= 1
    assert findings == [], "U+FFFD found at: " + ", ".join(findings)


def test_scan_reports_file_and_line(tmp_path):
    target = tmp_path / "modules" / "x" / "tests" / "t.py"
    target.parent.mkdir(parents=True)
    target.write_text("ok = 1\nbad = '" + REPLACEMENT + "'\n", encoding="utf-8")
    modules_dir = find_modules_dir(target)
    files_read, findings = scan_for_replacement_char(modules_dir)
    assert files_read == 1
    assert findings == ["modules/x/tests/t.py:2"]


def test_scan_ignores_the_spelled_out_name(tmp_path):
    target = tmp_path / "modules" / "x" / "tests" / "t.py"
    target.parent.mkdir(parents=True)
    target.write_text("\\N{REPLACEMENT CHARACTER}\n", encoding="utf-8")
    files_read, findings = scan_for_replacement_char(find_modules_dir(target))
    assert files_read == 1
    assert findings == []
