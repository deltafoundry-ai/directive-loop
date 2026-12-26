#!/usr/bin/env python3
"""
Blocking PreToolUse fence: a build's coding agent reads only its build, and a
session at the framework root never runs a shell inside a build.

In a coding session the Foreman starts (`DELTA_FOREMAN_SESSION=1`), the fence
refuses a tool call that names a path outside the build root and inside the
framework root (every other build under `data/` among them), inside the source
checkout that `.ai/source_root` names, or inside a temporary directory (`/tmp`,
`/var/tmp`, `/var/folders`, each also under `/private`). Two temporary paths
stay allowed, each named by the build's slug (the build root with each
character that is not a letter or a digit written as `-`): the build's own,
`/tmp/dl<slug>/` (the Foreman points `TMPDIR` at it), and Claude Code's own
directory for the build's sessions, `/tmp/claude-<uid>/<slug>/`. A path named
in a `docker` step is the container's, so the temporary rule skips it. Read, Write, Edit and NotebookEdit are checked
by their file path, Glob and Grep by their path, and Bash by every word of the
command that names a path, followed through `cd`.

In any other session whose root is not itself a build (`<root>/data/<name>`),
the fence refuses a Bash call that would run in, or leave the shell in, a
directory under `<root>/data/<name>/`, or under any other `data/<name>/` whose
`.ai/source_root` names the session's root (a project's build, made in a
framework checkout's `data/`): a shell inside a build writes the session's
tool calls into that build's event log. Reading a build by absolute
path stays allowed. A session whose root is a build, such as the Integration
Engineer's, is not checked.

Paths are compared lexically: `..` is resolved and a symlink is not followed.
Exit code 2 blocks the call and returns stderr to the agent. A call the fence
cannot parse is allowed.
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
TEMP_ROOTS = ("/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp", "/var/folders", "/private/var/folders")
_CLAUDE_TEMP_ROOTS = ("/tmp", "/private/tmp")
_OWN_TMPDIR_PREFIX = "dl"
_CLAUDE_USER_DIR_RE = re.compile(r"^claude-[0-9]+$")
_SLUG_RE = re.compile(r"[^A-Za-z0-9]")

DENIAL = (
    "Blocked by .claude/fence.py: {path} is outside this build ({build}). A coding agent "
    "reads only its own build and its milestone: never another build under data/, the "
    "framework root, or the source checkout. Work from the milestone; if it lacks what you "
    "need, declare that in your retrospective."
)
TEMP_DENIAL = (
    "Blocked by .claude/fence.py: {path} is outside this build ({build}): a temporary path "
    "another session may have written. Keep scratch files in $TMPDIR, this build's own "
    "temporary directory."
)
SHELL_DENIAL = (
    "Blocked by .claude/fence.py: this command would run a shell in {path}, inside the build "
    "{build}. A shell inside a build writes this session's tool calls into that build's event "
    "log. Read the build from outside it, by absolute path: Read, cat, grep, git -C <build>, "
    "docker compose --project-directory <build>."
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


def claude_slug(build: str) -> str:
    """The build's slug: Claude Code's name for its sessions' directory under /tmp/claude-<uid>/."""
    return _SLUG_RE.sub("-", build)


def _own_temp(path: str, build: str) -> bool:
    """True for a path in the build's own temporary directory or its sessions' directory."""
    for root in _CLAUDE_TEMP_ROOTS:
        if _within(path, root) and path != root:
            parts = os.path.relpath(path, root).split(os.sep)
            if parts[0] == _OWN_TMPDIR_PREFIX + claude_slug(build):
                return True
            return (
                len(parts) >= 2
                and _CLAUDE_USER_DIR_RE.match(parts[0]) is not None
                and parts[1] == claude_slug(build)
            )
    return False


def _foreign_temp(path: str, build: str) -> bool:
    """True for a temporary path outside the build and outside its own temporary directories."""
    return (
        any(_within(path, root) for root in TEMP_ROOTS)
        and not _within(path, build)
        and not _own_temp(path, build)
    )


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


def _bash_scan(command: str, cwd: str) -> tuple[list[str], list[str], list[str]]:
    """Scan ``command``: every word that names a path; those named outside a ``docker`` step;
    and every directory a step runs in, then the one the shell is left in, following ``cd``."""
    lexer = shlex.shlex(_strip_heredocs(command), posix=True, punctuation_chars=_PUNCT)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    words = list(lexer)
    paths, host_paths, dirs = [], [], []
    here, first, pending_cd, docker = cwd, True, False, False
    for word in words:
        if word in _SEPARATORS:
            first, pending_cd, docker = True, False, False
            continue
        assignment = first and _ASSIGNMENT_RE.match(word) is not None
        if first and not assignment:
            if word in ("cd", "pushd"):
                pending_cd = True
            else:
                dirs.append(here)
                docker = word == "docker"
        if assignment:
            candidates = [word.split("=", 1)[1]]
        else:
            candidates = [word] + ([word.split("=", 1)[1]] if "=" in word else [])
        for candidate in candidates:
            if candidate.startswith(("/", "~", ".")) or "/" in candidate:
                path = _normal(candidate, here)
                paths.append(path)
                if not docker:
                    host_paths.append(path)
        if pending_cd and not first:
            here, pending_cd = _normal(word, here), False
        if not assignment:
            first = False
    dirs.append(here)
    return paths, host_paths, dirs


def _bash_paths(command: str, cwd: str) -> list[str]:
    """Every word of ``command`` that names a path, normalized against its working directory."""
    return _bash_scan(command, cwd)[0]


def check(tool_name: str, tool_input: dict, cwd: str, build: str) -> str | None:
    """The denial for a coding agent's call that reaches outside ``build``, or None."""
    build = os.path.normpath(build)
    roots = fences(build)
    if not roots:
        return None
    if tool_name == "Bash":
        command = tool_input.get("command")
        if not isinstance(command, str):
            return None
        try:
            paths, host_paths, _ = _bash_scan(command, cwd)
        except ValueError:
            return None
    else:
        key = _PATH_KEYS.get(tool_name)
        value = tool_input.get(key) if key else None
        if not isinstance(value, str) or not value:
            return None
        paths = host_paths = [_normal(value, cwd)]
    for path in paths:
        if not _within(path, build) and any(_within(path, root) for root in roots):
            return DENIAL.format(path=path, build=build)
    for path in host_paths:
        if _foreign_temp(path, build):
            return TEMP_DENIAL.format(path=path, build=build)
    return None


def project_build(directory: str, root: str) -> str | None:
    """The build of the project at ``root`` that ``directory`` lies in: the ``data/<name>``
    directory at or above it whose ``.ai/source_root`` names ``root``. None for any other."""
    path = directory
    while True:
        parent = os.path.dirname(path)
        if parent == path:
            return None
        if os.path.basename(parent) == "data":
            try:
                source = (Path(path) / _SOURCE_RECORD).read_text(encoding="utf-8").strip()
            except OSError:
                source = ""
            if source and os.path.normpath(source) == root:
                return path
        path = parent


def shell_check(tool_name: str, tool_input: dict, cwd: str, root: str) -> str | None:
    """The denial for a Bash call, in a session at ``root``, that runs a shell inside a build."""
    root = os.path.normpath(root)
    if os.path.basename(os.path.dirname(root)) == "data":
        return None
    if tool_name != "Bash":
        return None
    command = tool_input.get("command")
    if not isinstance(command, str):
        return None
    try:
        _, _, dirs = _bash_scan(command, cwd)
    except ValueError:
        return None
    data = os.path.join(root, "data")
    for directory in dirs:
        if _within(directory, data) and directory != data:
            build = os.path.join(data, os.path.relpath(directory, data).split(os.sep)[0])
            return SHELL_DENIAL.format(path=directory, build=build)
        build = project_build(directory, root)
        if build is not None:
            return SHELL_DENIAL.format(path=directory, build=build)
    return None


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except (ValueError, OSError):
        return 0
    if not isinstance(payload, dict):
        return 0
    cwd = str(payload.get("cwd") or os.getcwd())
    root = str(os.environ.get("CLAUDE_PROJECT_DIR") or cwd)
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return 0
    tool_name = str(payload.get("tool_name", ""))
    if os.environ.get(_ON_VAR) == "1":
        denial = check(tool_name, tool_input, cwd, root)
    else:
        denial = shell_check(tool_name, tool_input, cwd, root)
    if denial is None:
        return 0
    print(denial, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
