from pathlib import Path

BAD = "\N{REPLACEMENT CHARACTER}"


def find_modules_dir(start: Path) -> Path:
    """Walk up from `start` to the first ancestor named `modules`."""
    for ancestor in start.resolve().parents:
        if ancestor.name == "modules":
            return ancestor
    raise AssertionError(f"no ancestor named 'modules' above {start}")


def scan_for_replacement_char(modules_dir: Path) -> tuple[int, list[tuple[str, int]]]:
    """Return (files read, [(path relative to modules' parent, 1-based line), ...])."""
    files_read = 0
    hits: list[tuple[str, int]] = []
    for path in sorted(modules_dir.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        files_read += 1
        for lineno, line in enumerate(text.splitlines(), start=1):
            if BAD in line:
                hits.append((path.relative_to(modules_dir.parent).as_posix(), lineno))
    return files_read, hits


def test_no_replacement_character_in_module_sources():
    modules_dir = find_modules_dir(Path(__file__))
    files_read, hits = scan_for_replacement_char(modules_dir)
    assert files_read >= 1
    assert not hits, "U+FFFD found: " + ", ".join(f"{p}:{n}" for p, n in hits)


def test_scan_reports_file_and_line_for_the_character(tmp_path):
    target = tmp_path / "modules" / "x" / "tests" / "t.py"
    target.parent.mkdir(parents=True)
    target.write_text("ok = 1\nbad = '" + BAD + "'\n", encoding="utf-8")
    files_read, hits = scan_for_replacement_char(tmp_path / "modules")
    assert files_read == 1
    assert hits == [("modules/x/tests/t.py", 2)]


def test_scan_ignores_the_escape_text_itself(tmp_path):
    target = tmp_path / "modules" / "x" / "tests" / "t.py"
    target.parent.mkdir(parents=True)
    target.write_text("\\N{REPLACEMENT CHARACTER}", encoding="utf-8")
    files_read, hits = scan_for_replacement_char(tmp_path / "modules")
    assert files_read == 1
    assert hits == []


def test_find_modules_dir_walks_up_to_first_modules_ancestor(tmp_path):
    deep = tmp_path / "modules" / "a" / "b" / "f.py"
    assert find_modules_dir(deep) == (tmp_path / "modules").resolve()
