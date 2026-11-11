#!/usr/bin/env python3
"""
Blocking PreToolUse guard for the Bash tool.

Refuses a command that runs Python on the host, or that writes a file in the
project tree through the shell: `sed -i` / `perl -i`, a `cat`/`echo`/`printf`
redirection, or `tee`. Exit code 2 blocks the call and returns stderr to the
agent. A command inside `docker compose exec` runs in the container and is not
checked. A command the guard cannot parse is allowed; the shell rejects it too.

The guard is off when its own environment sets `DELTA_SHELL_GUARD=off`. That is
the environment of the Claude Code session, so it is set when the session is
started, and no Bash command can set it.
"""

import json
import os
import re
import shlex
import sys
from pathlib import Path

_PUNCT = ";&|()<>\n"
_SEPARATOR_CHARS = set(";&|()\n")
_OUT_REDIRECTS = {">", ">>", ">|", "&>", "&>>", ">&"}
_IN_REDIRECTS = {"<", "<<", "<<-", "<<<", "<&", "<>"}
_HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_VARIABLE_RE = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
_PYTHON_RE = re.compile(r"^(?:python|pypy)(?:\d+(?:\.\d+)*)?$")
_IN_PLACE_FLAG_RE = re.compile(r"^-[A-Za-z0-9]*i")
_WRAPPERS = {"env", "sudo", "time", "nice", "nohup", "exec", "command", "builtin", "timeout", "xargs"}
_RUNNERS = {"poetry", "uv", "pipenv", "pdm"}
_SHELLS = {"bash", "sh", "zsh"}
_WRITERS = {"", ":", "cat", "echo", "printf"}

DENIAL = (
    "Blocked by .claude/guard_shell.py: {reason}. Edit files with the Edit or Write tool, "
    "never through a shell. Run Python only in the container: "
    "docker compose exec -T delta python ... < /dev/null"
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


def _segments(command: str) -> list[tuple[list[str], list[str]]]:
    lexer = shlex.shlex(_strip_heredocs(command), posix=True, punctuation_chars=_PUNCT)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    segments, words, targets = [], [], []
    tokens = iter(lexer)
    for token in tokens:
        if token and set(token) <= set(_PUNCT):
            if token in _OUT_REDIRECTS:
                targets.append(next(tokens, ""))
                continue
            if token in _IN_REDIRECTS:
                next(tokens, None)
                continue
            if set(token) & _SEPARATOR_CHARS:
                segments.append((words, targets))
                words, targets = [], []
                continue
        words.append(token)
    segments.append((words, targets))
    return [(w, t) for w, t in segments if w or t]


def _command(words: list[str]) -> tuple[str, list[str]]:
    i = 0
    while i < len(words):
        word = words[i]
        name = os.path.basename(word)
        if _ASSIGNMENT_RE.match(word):
            i += 1
        elif name in _WRAPPERS:
            i += 1
            while i < len(words) and (words[i].startswith("-") or _ASSIGNMENT_RE.match(words[i]) or words[i][:1].isdigit()):
                i += 1
        elif name in _RUNNERS and words[i + 1 : i + 2] == ["run"]:
            i += 2
            while i < len(words) and words[i].startswith("-"):
                i += 1
        else:
            return name, words[i + 1 :]
    return "", []


def _expand(word: str, variables: dict[str, str]) -> str:
    def value(match: re.Match) -> str:
        name = match.group(1) or match.group(2)
        return variables.get(name, os.environ.get(name, match.group(0)))

    return _VARIABLE_RE.sub(value, os.path.expanduser(word))


def _in_tree(path: str, cwd: Path, root: Path) -> bool:
    if not path or path.startswith("/dev/") or path[:1] == "&" or path.isdigit() or path == "-":
        return False
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = cwd / candidate
    try:
        candidate.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def _in_place_files(name: str, args: list[str]) -> list[str]:
    files, script_given, skip = [], False, False
    for arg in args:
        if skip:
            skip = False
        elif arg in ("-e", "-f", "--expression", "--file"):
            script_given, skip = True, True
        elif arg.startswith(("--expression=", "--file=")):
            script_given = True
        elif arg and not arg.startswith("-"):
            files.append(arg)
    return files[1:] if name == "sed" and not script_given else files


def check(command: str, cwd: Path, root: Path, variables: dict[str, str] | None = None) -> str | None:
    """Return the reason `command` is refused, or None when it is allowed."""
    try:
        segments = _segments(command)
    except ValueError:
        return None
    variables = dict(variables or {})

    def in_tree(path: str) -> bool:
        return _in_tree(_expand(path, variables), cwd, root)

    for words, targets in segments:
        name, args = _command(words)
        if name.startswith("#"):
            continue
        if not name and words and all(_ASSIGNMENT_RE.match(w) for w in words):
            variables.update(w.split("=", 1) for w in words)
            continue
        if name == "cd":
            cwd = cwd / _expand(args[0], variables) if args else cwd
            continue
        if name in _SHELLS and "-c" in args[:-1]:
            reason = check(args[args.index("-c") + 1], cwd, root, variables)
            if reason:
                return reason
            continue
        if _PYTHON_RE.match(name):
            return f"host Python (`{name}`)"
        if name in ("sed", "perl") and any(_IN_PLACE_FLAG_RE.match(a) or a.startswith("--in-place") for a in args):
            if any(in_tree(f) for f in _in_place_files(name, args)):
                return f"an in-place `{name} -i` edit in the project tree"
        if name in _WRITERS and any(in_tree(t) for t in targets):
            return f"a shell redirection into the project tree (`{name or '>'}`)"
        if name == "tee" and any(in_tree(a) for a in args if not a.startswith("-")):
            return "`tee` into the project tree"
    return None


def main() -> int:
    if os.environ.get("DELTA_SHELL_GUARD") == "off":
        return 0
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    if payload.get("tool_name") != "Bash":
        return 0
    command = (payload.get("tool_input") or {}).get("command") or ""
    cwd = Path(payload.get("cwd") or os.getcwd())
    root = Path(os.environ.get("CLAUDE_PROJECT_DIR") or cwd)
    reason = check(command, cwd, root)
    if reason is None:
        return 0
    sys.stderr.write(DENIAL.format(reason=reason) + "\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
