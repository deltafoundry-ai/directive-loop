from pathlib import Path

REPLACEMENT = "\N{REPLACEMENT CHARACTER}"


def find_modules_dir(start: Path) -> Path:
    for ancestor in start.resolve().parents:
        if ancestor.name == "modules":
            return ancestor
    raise AssertionError(f"no ancestor named 'modules' above {start}")


def scan_for_replacement_char(modules_dir: Path) -> tuple[list[str], int]:
    hits: list[str] = []
    count = 0
    for path in sorted(modules_dir.rglob("*.py")):
        count += 1
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if REPLACEMENT in line:
                hits.append(f"{path.relative_to(modules_dir.parent)}:{lineno}")
    return hits, count


def test_no_replacement_character_in_modules():
    modules_dir = find_modules_dir(Path(__file__))
    hits, count = scan_for_replacement_char(modules_dir)
    assert count >= 1
    assert hits == [], f"U+FFFD found at: {hits}"


def test_scanner_flags_replacement_character_in_synthesized_tree(tmp_path):
    modules = tmp_path / "modules"
    bad = modules / "x" / "tests" / "t.py"
    bad.parent.mkdir(parents=True)
    bad.write_text(f"ok = 1\nbad = '{REPLACEMENT}'\n", encoding="utf-8")
    clean = modules / "x" / "tests" / "u.py"
    clean.write_text("text = '\\N{REPLACEMENT CHARACTER}'\n", encoding="utf-8")
    hits, count = scan_for_replacement_char(modules)
    assert count == 2
    assert hits == ["modules/x/tests/t.py:2"]
