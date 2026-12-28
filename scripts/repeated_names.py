"""List the functions and classes a build defines twice in one scope.

Run by scripts/repeated_names.sh inside the framework container, after a build and before its review.
A second `def` or `class` of one name in one scope replaces the first without a warning: a test
defined twice in a test file runs once, and the suite stays green (console-58-1, RL58M-3).

A definition is listed when an earlier definition in the same scope has its name. A scope is a
module, or the body of one class (a nested class is its own scope). Only the scope's own statements
count: a definition inside an `if`, `try` or function body is not compared, because alternatives in
branches are how a module picks one of two definitions. A definition that carries `@overload`, or a
decorator ending in `.setter`, `.getter`, `.deleter` or `.register`, reuses a name on purpose and is
not compared, and neither is the throwaway name `_` (a decorator that registers each `def _`).

    scripts/repeated_names.sh <build root>

Every `.py` file under the build is read, except under a folder whose name starts with a dot,
`__pycache__`, `node_modules`, `venv`, `site-packages`, and the build's own top-level `data/`.
Prints one line per repeat (file, line, name, the first line, the scope), and one per file that could
not be read or parsed. Exits 0 when there is nothing to read, 1 when it lists a line, and 2 when it
cannot check the build.
"""

import ast
import os
import sys
from pathlib import Path
from typing import List

_DATA = Path("/app/data")
_SKIPPED_DIRS = {"__pycache__", "node_modules", "venv", "site-packages"}
_PURPOSEFUL_SUFFIXES = (".setter", ".getter", ".deleter", ".register")
_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _decorator_name(node: ast.expr) -> str:
    """Return a decorator's dotted name, without a call's arguments; '' when it has none."""
    if isinstance(node, ast.Call):
        node = node.func
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return ""


def _reuses_on_purpose(node: ast.AST) -> bool:
    """True when the definition's decorators say it shares its name on purpose."""
    for decorator in getattr(node, "decorator_list", []):
        name = _decorator_name(decorator)
        if name in ("overload", "typing.overload") or name.endswith(_PURPOSEFUL_SUFFIXES):
            return True
    return False


def repeats(tree: ast.Module) -> List[tuple]:
    """Return (line, name, first line, scope) for each repeated definition, in line order."""
    found = []

    def scan(body: list, scope: str) -> None:
        first = {}
        for node in body:
            if not isinstance(node, _DEFINITIONS):
                continue
            if isinstance(node, ast.ClassDef):
                scan(node.body, f"class {node.name}" if scope == "the module" else f"{scope}.{node.name}")
            if node.name == "_" or _reuses_on_purpose(node):
                continue
            if node.name in first:
                found.append((node.lineno, node.name, first[node.name], scope))
            else:
                first[node.name] = node.lineno

    scan(tree.body, "the module")
    return sorted(found)


def python_files(root: Path) -> List[Path]:
    """Return the build's .py files in path order, without the skipped folders."""
    files = []
    for folder, dirs, names in os.walk(root):
        here = Path(folder)
        dirs[:] = [
            d for d in dirs
            if not d.startswith(".") and d not in _SKIPPED_DIRS and not (here == root and d == "data")
        ]
        files.extend(here / name for name in names if name.endswith(".py"))
    return sorted(files, key=lambda path: path.relative_to(root).as_posix())


def check_file(path: Path, root: Path) -> List[str]:
    """Return the report lines for one file."""
    rel = path.relative_to(root).as_posix()
    try:
        tree = ast.parse(path.read_bytes(), filename=rel)
    except (OSError, ValueError, SyntaxError) as exc:
        return [f"{rel}: could not be parsed: {exc}"]
    return [
        f"{rel}:{line}: {name} is defined again (first at line {first}) in {scope}"
        for line, name, first, scope in repeats(tree)
    ]


def main(argv: List[str], data: Path = _DATA) -> int:
    if len(argv) != 2:
        print("usage: scripts/repeated_names.sh <build root>", file=sys.stderr)
        return 2
    root = data / argv[1]
    files = python_files(root) if root.is_dir() else []
    if not files:
        print(f"no Python files in data/{argv[1]}", file=sys.stderr)
        return 2
    report = [line for path in files for line in check_file(path, root)]
    for line in report:
        print(line)
    print(f"{len(files)} files read, {len(report)} lines to read", file=sys.stderr)
    return 1 if report else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
