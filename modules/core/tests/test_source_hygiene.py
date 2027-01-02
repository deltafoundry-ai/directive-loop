"""Repository-wide source checks over every ``*.py`` file under ``modules/``."""

import ast
from collections.abc import Iterator
from pathlib import Path

REPLACEMENT = "\N{REPLACEMENT CHARACTER}"
OVERLOAD_DECORATORS = {"overload", "typing.overload"}
REDEFINING_SUFFIXES = (".setter", ".getter", ".deleter", ".register")


def find_modules_dir() -> Path:
    """Return the first ancestor of this file named ``modules``."""
    return next(p for p in Path(__file__).resolve().parents if p.name == "modules")


def scan_for_replacement_character(root: Path) -> tuple[int, list[tuple[str, int]]]:
    """Return the number of files read and each ``(file, line)`` holding U+FFFD."""
    files_read = 0
    hits = []
    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        files_read += 1
        for number, line in enumerate(text.split("\n"), start=1):
            if REPLACEMENT in line:
                hits.append((path.relative_to(root).as_posix(), number))
    return files_read, hits


def dotted_name(decorator: ast.expr) -> str:
    """Return a decorator's dotted name, looking through a call."""
    node = decorator.func if isinstance(decorator, ast.Call) else decorator
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def duplicates_in_scope(
    body: list[ast.stmt], scope: str
) -> Iterator[tuple[str, int, int, str]]:
    """Yield ``(name, line, first line, scope)`` for each repeated definition.

    Only direct statements of a module or class body are compared, so
    definitions in a branch or a function body are never seen.
    """
    first_lines: dict[str, int] = {}
    for node in body:
        if not isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            continue
        if isinstance(node, ast.ClassDef):
            prefix = "class " if scope == "module" else f"{scope}."
            yield from duplicates_in_scope(node.body, prefix + node.name)
        decorators = [dotted_name(d) for d in node.decorator_list]
        if node.name == "_" or any(
            d in OVERLOAD_DECORATORS or d.endswith(REDEFINING_SUFFIXES)
            for d in decorators
        ):
            continue
        if node.name in first_lines:
            yield node.name, node.lineno, first_lines[node.name], scope
        else:
            first_lines[node.name] = node.lineno


def scan_for_duplicate_definitions(root: Path) -> tuple[int, list[str]]:
    """Return the number of files parsed and a message for each problem."""
    files_parsed = 0
    problems = []
    for path in sorted(root.rglob("*.py")):
        file = path.relative_to(root).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=file)
        except (SyntaxError, ValueError) as error:
            problems.append(f"{file}: does not parse: {error}")
            continue
        files_parsed += 1
        for name, line, first, scope in duplicates_in_scope(tree.body, "module"):
            problems.append(
                f"{file}:{line}: {name} already defined at line {first} in {scope}"
            )
    return files_parsed, problems


def test_no_replacement_character_under_modules():
    files_read, hits = scan_for_replacement_character(find_modules_dir())

    assert files_read >= 1
    assert not hits, "U+FFFD found at: " + ", ".join(f"{f}:{n}" for f, n in hits)


def test_replacement_character_scan_reports_file_and_line(tmp_path):
    tests_dir = tmp_path / "modules" / "x" / "tests"
    tests_dir.mkdir(parents=True)
    (tests_dir / "t.py").write_text(
        f"first = 1\nsecond = '{REPLACEMENT}'\n", encoding="utf-8"
    )
    (tests_dir / "escaped.py").write_text(
        r'name = "\N{REPLACEMENT CHARACTER}"' + "\n", encoding="utf-8"
    )

    _, hits = scan_for_replacement_character(tmp_path)

    assert hits == [("modules/x/tests/t.py", 2)]


def test_no_name_defined_twice_under_modules():
    files_parsed, problems = scan_for_duplicate_definitions(find_modules_dir())

    assert files_parsed >= 1
    assert not problems, "\n".join(problems)


def test_duplicate_scan_reports_each_violation(tmp_path):
    sources = {
        "functions.py": "def f():\n    pass\ndef f():\n    pass\n",
        "methods.py": (
            "class C:\n"
            "    def m(self):\n"
            "        pass\n"
            "    async def m(self):\n"
            "        pass\n"
        ),
        "classes.py": "class C:\n    pass\nclass C:\n    pass\n",
        "nested.py": (
            "class Outer:\n"
            "    class Inner:\n"
            "        def m(self):\n"
            "            pass\n"
            "        def m(self):\n"
            "            pass\n"
        ),
        "broken.py": "def (:\n",
    }
    for file, source in sources.items():
        (tmp_path / file).write_text(source, encoding="utf-8")

    files_parsed, problems = scan_for_duplicate_definitions(tmp_path)

    assert files_parsed == 4
    assert problems[0].startswith("broken.py: does not parse")
    assert problems[1:] == [
        "classes.py:3: C already defined at line 1 in module",
        "functions.py:3: f already defined at line 1 in module",
        "methods.py:4: m already defined at line 2 in class C",
        "nested.py:5: m already defined at line 3 in class Outer.Inner",
    ]


def test_duplicate_scan_ignores_permitted_repeats(tmp_path):
    source = '''\
import typing
from typing import overload


def shared():
    pass


class C:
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
    def branch():
        pass
else:
    def branch():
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
'''
    (tmp_path / "allowed.py").write_text(source, encoding="utf-8")

    assert scan_for_duplicate_definitions(tmp_path) == (1, [])
