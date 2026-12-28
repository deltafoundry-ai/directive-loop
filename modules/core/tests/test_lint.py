"""Source scans over every `*.py` file under `modules/`."""

import ast
from pathlib import Path

_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_EXEMPT_SUFFIXES = (".setter", ".getter", ".deleter", ".register")


def _find_modules_dir(start: Path) -> Path:
    return next(parent for parent in start.parents if parent.name == "modules")


def _python_files(modules_dir: Path) -> list[Path]:
    return sorted(path for path in modules_dir.rglob("*.py") if path.is_file())


def _label(path: Path, modules_dir: Path) -> str:
    return path.relative_to(modules_dir.parent).as_posix()


def _replacement_characters(modules_dir: Path) -> list[tuple[str, int]]:
    found = []
    for path in _python_files(modules_dir):
        # split("\n"), not splitlines(): a form feed must not shift line numbers.
        lines = path.read_text(encoding="utf-8").split("\n")
        for number, line in enumerate(lines, start=1):
            if "\N{REPLACEMENT CHARACTER}" in line:
                found.append((_label(path, modules_dir), number))
    return found


def _dotted_name(node: ast.expr) -> str:
    if isinstance(node, ast.Call):
        node = node.func
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted_name(node.value)}.{node.attr}"
    return ""


def _is_exempt(node: ast.stmt) -> bool:
    if node.name == "_":
        return True
    names = [_dotted_name(decorator) for decorator in node.decorator_list]
    return any(
        name in ("overload", "typing.overload") or name.endswith(_EXEMPT_SUFFIXES)
        for name in names
    )


def _scan_scope(body: list[ast.stmt], scope: str, label: str) -> list[str]:
    """Report repeats among the direct statements of a module or class body."""
    problems = []
    first_lines: dict[str, int] = {}
    for node in body:
        if not isinstance(node, _DEFINITIONS):
            continue
        if not _is_exempt(node):
            if node.name in first_lines:
                problems.append(
                    f"{label}:{node.lineno}: {node.name!r} already defined at line "
                    f"{first_lines[node.name]} in {scope}"
                )
            else:
                first_lines[node.name] = node.lineno
        if isinstance(node, ast.ClassDef):
            outer = "" if scope == "module" else f"{scope.removeprefix('class ')}."
            problems += _scan_scope(node.body, f"class {outer}{node.name}", label)
    return problems


def _duplicate_definitions(modules_dir: Path) -> tuple[int, list[str]]:
    """Return the number of files parsed and every problem found."""
    parsed = 0
    problems = []
    for path in _python_files(modules_dir):
        label = _label(path, modules_dir)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, ValueError) as error:
            problems.append(f"{label}: does not parse: {error}")
            continue
        parsed += 1
        problems += _scan_scope(tree.body, "module", label)
    return parsed, problems


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_no_source_holds_the_replacement_character():
    modules_dir = _find_modules_dir(Path(__file__))
    assert _python_files(modules_dir)

    found = _replacement_characters(modules_dir)

    assert not found, "U+FFFD found at: " + ", ".join(f"{p}:{n}" for p, n in found)


def test_replacement_character_scan_reports_file_and_line(tmp_path):
    _write(tmp_path, "modules/x/tests/t.py", "a = 1\nb = '\N{REPLACEMENT CHARACTER}'\n")
    _write(tmp_path, "modules/x/tests/escaped.py", r"c = '\N{REPLACEMENT CHARACTER}'")

    found = _replacement_characters(tmp_path / "modules")

    assert found == [("modules/x/tests/t.py", 2)]


def test_no_name_is_defined_twice_in_one_scope():
    parsed, problems = _duplicate_definitions(_find_modules_dir(Path(__file__)))

    assert parsed
    assert not problems, "\n".join(problems)


def test_duplicate_scan_reports_repeats(tmp_path):
    _write(
        tmp_path,
        "modules/functions.py",
        "def f():\n    pass\ndef f():\n    pass\n",
    )
    _write(
        tmp_path,
        "modules/methods.py",
        "class C:\n    def m(self):\n        pass\n    async def m(self):\n        pass\n",
    )
    _write(
        tmp_path,
        "modules/classes.py",
        "class D:\n    pass\nclass D:\n    pass\n",
    )
    _write(
        tmp_path,
        "modules/nested.py",
        "class Outer:\n    class Inner:\n        def n(self):\n            pass\n"
        "        def n(self):\n            pass\n",
    )
    _write(tmp_path, "modules/broken.py", "def (:\n")

    parsed, problems = _duplicate_definitions(tmp_path / "modules")

    assert parsed == 4
    assert problems[0].startswith("modules/broken.py: does not parse")
    assert problems[1:] == [
        "modules/classes.py:3: 'D' already defined at line 1 in module",
        "modules/functions.py:3: 'f' already defined at line 1 in module",
        "modules/methods.py:4: 'm' already defined at line 2 in class C",
        "modules/nested.py:5: 'n' already defined at line 3 in class Outer.Inner",
    ]


def test_duplicate_scan_ignores_legitimate_repeats(tmp_path):
    source = """\
import typing
from typing import overload


def shared():
    pass


class Holder:
    def shared(self):
        pass

    @property
    def x(self):
        return 1

    @x.setter
    def x(self, value):
        pass


@overload
def g(a: int) -> int: ...
@typing.overload
def g(a: str) -> str: ...
def g(a):
    return a


if typing.TYPE_CHECKING:
    def branched():
        pass
else:
    def branched():
        pass


def outer():
    def inner():
        pass

    def inner():
        pass


def _():
    pass


def _():
    pass
"""
    _write(tmp_path, "modules/fine.py", source)

    parsed, problems = _duplicate_definitions(tmp_path / "modules")

    assert parsed == 1
    assert problems == []
