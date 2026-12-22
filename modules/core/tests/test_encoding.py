"""Guard against U+FFFD in the Python sources under ``modules/``."""
from pathlib import Path

REPLACEMENT = "\N{REPLACEMENT CHARACTER}"


def _modules_dir() -> Path:
    return next(p for p in Path(__file__).resolve().parents if p.name == "modules")


def _scan(modules_dir: Path) -> tuple[int, list[tuple[str, int]]]:
    """Return the number of files read and each ``(file, line)`` holding U+FFFD."""
    files_read = 0
    hits = []
    for path in sorted(modules_dir.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        files_read += 1
        name = path.relative_to(modules_dir.parent).as_posix()
        hits.extend(
            (name, number)
            for number, line in enumerate(text.split("\n"), start=1)
            if REPLACEMENT in line
        )
    return files_read, hits


def test_no_source_file_holds_the_replacement_character():
    files_read, hits = _scan(_modules_dir())

    assert files_read > 0
    assert not hits, "U+FFFD found at: " + ", ".join(
        f"{name}:{number}" for name, number in hits
    )


def test_scan_reports_the_file_and_line_of_the_character(tmp_path):
    target = tmp_path / "modules" / "x" / "tests" / "t.py"
    target.parent.mkdir(parents=True)
    target.write_text(f"first = 1\nsecond = '{REPLACEMENT}'\n", encoding="utf-8")

    _, hits = _scan(tmp_path / "modules")

    assert hits == [("modules/x/tests/t.py", 2)]


def test_scan_ignores_the_escaped_name_as_text(tmp_path):
    target = tmp_path / "modules" / "x" / "tests" / "t.py"
    target.parent.mkdir(parents=True)
    target.write_text(r"value = '\N{REPLACEMENT CHARACTER}'", encoding="utf-8")

    files_read, hits = _scan(tmp_path / "modules")

    assert files_read == 1
    assert hits == []
