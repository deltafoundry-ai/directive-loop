#!/usr/bin/env python3
"""
Blocking PreToolUse fence: a build's coding agent reads only its build.

Refuses a tool call that names a path outside the build root and inside the
framework root (every other build under `data/` among them) or inside the
source checkout that `.ai/source_root` names. Read, Write, Edit and
NotebookEdit are checked by their file path, Glob and Grep by their path, and
Bash by every word of the command that names a path, followed through `cd`.
Paths are compared lexically: `..` is resolved and a symlink is not followed.
Exit code 2 blocks the call and returns stderr to the agent. A call the fence
cannot parse is allowed.

The fence is on only when its own environment sets `DELTA_FOREMAN_SESSION=1`.
The Foreman sets it for the coding agent it starts, and no other session has
it, so the Integration Engineer and the parent roles are never fenced.
"""

import json
import os
import re
import shlex
import sys
from pathlib import Path

_ON_VAR = "DELTA_FOREMAN_SESSION"
_SOURCE_RECORD = Path(".ai") / "source_root"
_PUNCT = ";&|()<>\n"
_SEPARATORS = {";", "&", "&&", "|", "||", "(", ")", "\n", ";;", "|&"}
_HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PATH_KEYS = {
    "Read": "file_path",
    "Write": "file_path",
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "NotebookEdit": "notebook_path",
    "Glob": "path",
    "Grep": "path",
}

DENIAL = (
    "Blocked by .claude/fence.py: {path} is outside this build ({build}). A coding agent "
    "reads only its own build and its milestone: never another build under data/, the "
    "framework root, or the source checkout. Work from the milestone; if it lacks what you "
    "need, declare that in your retrospective."
)


def _normal(path: str, cwd: str) -> str:
    expanded = os.path.expanduser(os.path.expandvars(path))
    return os.path.normpath(os.path.join(cwd, expanded))


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def fences(build: str) -> list[str]:
    """The roots a coding agent in ``build`` must not reach."""
    roots = []
    parent = os.path.dirname(build)
    if os.path.basename(parent) == "data":
        roots.append(os.path.dirname(parent))
    record = Path(build) / _SOURCE_RECORD
    try:
        source = record.read_text(encoding="utf-8").strip()
    except OSError:
        source = ""
    if source:
        roots.append(os.path.normpath(source))
    return roots


def _strip_heredocs(command: str) -> str:
    kept, pending = [], []
    for line in command.split("\n"):
        if pending:
            dash, word = pending[0]
            if (line.lstrip("\t") if dash else line) == word:
                pending.pop(0)
            continue
        kept.append(line)
        pending = [(m.group(1) == "-", m.group(3)) for m in _HEREDOC_RE.finditer(line)]
    return "\n".join(kept)


def _bash_paths(command: str, cwd: str) -> list[str]:
    """Every word of ``command`` that names a path, normalized against its working directory."""
    lexer = shlex.shlex(_strip_heredocs(command), posix=True, punctuation_chars=_PUNCT)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    words = list(lexer)
    paths, here, first, pending_cd = [], cwd, True, False
    for word in words:
        if word in _SEPARATORS:
            first, pending_cd = True, False
            continue
        if first and _ASSIGNMENT_RE.match(word):
            candidates = [word.split("=", 1)[1]]
        else:
            candidates = [word] + ([word.split("=", 1)[1]] if "=" in word else [])
        for candidate in candidates:
            if candidate.startswith(("/", "~", ".")) or "/" in candidate:
                paths.append(_normal(candidate, here))
        if pending_cd:
            here, pending_cd = _normal(word, here), False
        elif first and word in ("cd", "pushd"):
            pending_cd = True
        if not (first and _ASSIGNMENT_RE.match(word)):
            first = False
    return paths


def check(tool_name: str, tool_input: dict, cwd: str, build: str) -> str | None:
    """The denial for a call that reaches outside ``build``, or None."""
    build = os.path.normpath(build)
    roots = fences(build)
    if not roots:
        return None
    if tool_name == "Bash":
        command = tool_input.get("command")
        if not isinstance(command, str):
            return None
        try:
            paths = _bash_paths(command, cwd)
        except ValueError:
            return None
    else:
        key = _PATH_KEYS.get(tool_name)
        value = tool_input.get(key) if key else None
        if not isinstance(value, str) or not value:
            return None
        paths = [_normal(value, cwd)]
    for path in paths:
        if not _within(path, build) and any(_within(path, root) for root in roots):
            return DENIAL.format(path=path, build=build)
    return None


def main() -> int:
    if os.environ.get(_ON_VAR) != "1":
        return 0
    try:
        payload = json.load(sys.stdin)
    except (ValueError, OSError):
        return 0
    if not isinstance(payload, dict):
        return 0
    cwd = payload.get("cwd") or os.getcwd()
    build = os.environ.get("CLAUDE_PROJECT_DIR") or cwd
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return 0
    denial = check(str(payload.get("tool_name", "")), tool_input, str(cwd), str(build))
    if denial is None:
        return 0
    print(denial, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
