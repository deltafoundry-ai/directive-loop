#!/usr/bin/env python3
"""
Centralized Event Logger for Claude Code Hooks.

Finds project root and writes to canonical claude_code_events.jsonl
regardless of current working directory. The Foreman calculates duration
by measuring the delta between consecutive event timestamps.

Handles five hook events:
- PreToolUse  → writes type="tool_use" with tool_input and tool_use_id and,
                for Bash, writes: the files in the project tree the command
                writes by name (an output redirection's target, a `tee` operand,
                an in-place `sed`/`perl` file), as absolute paths. A command the
                hook cannot parse records none. The record is written before the
                call runs: a call with no tool_result never ran.
- PostToolUse → writes type="tool_result" with is_error, tool_use_id and,
                when Claude Code reports it, duration_ms (the tool's own run time)
- PostToolUseFailure → writes type="tool_result" with is_error true, for a call
                       that failed (Claude Code sends no PostToolUse for it)
- UserPromptSubmit → writes type="user_prompt_submit" with prompt content
                     (session-start / prompt-boundary marker)
- Stop → writes type="stop" (session-end marker)
Consumer discriminates by ``type``.

Every event also carries three context fields the W-16 correlation
work (cde-38-12 sprint theme — live operator-facing observability
during long tool calls) depends on:
- ``session_id`` — Claude Code session UUID.
- ``transcript_path`` — direct local file path to the session JSONL
  (e.g., ``~/.claude/projects/<project>/<session-id>.jsonl``). Contains
  the full reasoning content locally; downstream Phase 2 analyzers can
  read it directly.
- ``cwd`` — current working directory at the time of the hook fire.
  Surfaces parent-vs-target cross-contamination (cde-38-12 cycle-20
  M7 finding: implementer ran parent compose from target context;
  hidden in tool_use/tool_result alone but visible in cwd).

And ``foreman_session``: true when the Foreman started the session (it sets
``DELTA_FOREMAN_SESSION=1`` in the coding agent's environment), false for any
other session working in the tree.

Per-tool-call hang attribution model (cde-38-11 iteration): tool_use →
tool_result delta = tool execution time (external — network/IO/shell);
tool_result → next tool_use delta = agent thinking time (Claude's own
processing). No consumer lives inside the framework — modules/orchestrator/src/app/orchestrator/observability.py
is the WRITER of the sibling MILESTONE_START/END stream (C-003); readers are gate harnesses and the operator console. See that module
for the consumer side.
"""

import os
import re
import shlex
import sys
import json
from pathlib import Path
from datetime import datetime, timezone
from typing import Iterator, NamedTuple

# Shell command parsing: the Bash record's `writes`, and the input of `guard_shell.py`.

_PUNCT = ";&|()<>\n"
_OUT_REDIRECTS = {">", ">>", ">|", "&>", "&>>", ">&"}
_IN_REDIRECTS = {"<", "<<", "<<-", "<<<", "<&", "<>"}
_PIPES = {"|", "|&"}
_HEREDOC_RE = re.compile(r"(?<!<)<<(?!<)(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_VARIABLE_RE = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
_IN_PLACE_FLAG_RE = re.compile(r"^-[A-Za-z0-9]*i")
SHELL_COMMAND_FLAG_RE = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$")
_WRAPPERS = {"env", "sudo", "time", "nice", "nohup", "exec", "command", "builtin", "timeout", "xargs"}
_RUNNERS = {"poetry", "uv", "pipenv", "pdm"}
_DECLARATIONS = {"export", "declare", "local", "readonly"}
SHELLS = {"bash", "sh", "zsh"}


class Step(NamedTuple):
    """One simple command of a command line."""

    name: str  # the command word's basename, after assignments, wrappers and runners
    args: list[str]  # its arguments, variables expanded
    targets: list[str]  # its output redirection targets, variables expanded
    fed: bool  # its standard input is a pipe, an input redirection, a heredoc or `&`'s /dev/null
    cwd: Path  # the directory it runs in, following `cd`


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


def _segments(command: str) -> list[tuple[list[str], list[str], bool]]:
    lexer = shlex.shlex(_strip_heredocs(command), posix=True, punctuation_chars=_PUNCT)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    segments, words, targets, fed = [], [], [], False
    tokens = iter(lexer)
    for token in tokens:
        if not token or not set(token) <= set(_PUNCT):
            words.append(token)
            continue
        if token in _OUT_REDIRECTS or token in _IN_REDIRECTS:
            if words and words[-1].isdigit():
                words.pop()  # a file-descriptor number: `2>`, `0<`
            operand = next(tokens, "")
            if token in _OUT_REDIRECTS:
                targets.append(operand)
            else:
                fed = True
            continue
        if not words and not targets and set(token) <= set("()"):
            continue  # a group opening: its first command takes the pending input
        core = token.strip("()")
        segments.append((words, targets, fed or core == "&"))
        words, targets, fed = [], [], core in _PIPES
    segments.append((words, targets, fed))
    return [segment for segment in segments if segment[0] or segment[1]]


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


def walk(command: str, cwd: Path, variables: dict[str, str] | None = None, fed: bool = False) -> Iterator[Step]:
    """Yield each simple command of `command`, entering `bash -c` strings.

    Tracks `cd` and variables the command assigns. Raises ValueError when the
    command cannot be tokenized (an unterminated quote).
    """
    variables = dict(variables or {})
    for words, targets, segment_fed in _segments(command):
        name, args = _command(words)
        if name.startswith("#"):
            continue
        if not name and words and all(_ASSIGNMENT_RE.match(w) for w in words):
            variables.update(w.split("=", 1) for w in words)
            continue
        if name in _DECLARATIONS:
            variables.update(a.split("=", 1) for a in args if _ASSIGNMENT_RE.match(a))
        if name == "cd":
            cwd = cwd / _expand(args[0], variables) if args else cwd
            continue
        step = Step(
            name,
            [_expand(a, variables) for a in args],
            [_expand(t, variables) for t in targets],
            fed or segment_fed,
            cwd,
        )
        yield step
        flag = next((i for i, a in enumerate(args[:-1]) if SHELL_COMMAND_FLAG_RE.match(a)), None)
        if name in SHELLS and flag is not None:
            yield from walk(args[flag + 1], cwd, variables, step.fed)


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


def _tree_path(path: str, cwd: Path, root: Path) -> str | None:
    if not path or path.startswith("/dev/") or path[:1] == "&" or path.isdigit() or path == "-":
        return None
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = cwd / candidate
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError:
        return None
    return str(resolved)


def shell_writes(command: str, cwd: Path, root: Path) -> list[str]:
    """The files in `root`'s tree that `command` writes by name, as absolute paths."""
    found: list[str] = []
    try:
        for step in walk(command, cwd):
            paths = list(step.targets)
            if step.name == "tee":
                paths += [a for a in step.args if not a.startswith("-")]
            if step.name in ("sed", "perl") and any(
                _IN_PLACE_FLAG_RE.match(a) or a.startswith("--in-place") for a in step.args
            ):
                paths += _in_place_files(step.name, step.args)
            for path in paths:
                resolved = _tree_path(path, step.cwd, root)
                if resolved and resolved not in found:
                    found.append(resolved)
    except (ValueError, OSError, RuntimeError):
        return []
    return found


def find_project_root():
    """
    Return the project root whose `.claude/claude_code_events.jsonl` gets the line.

    Claude Code sets CLAUDE_PROJECT_DIR to the directory the session started in, and
    that directory is the root, wherever the shell has moved since. Only when it is
    unset, traverse up from CWD to the first .ai directory (the framework's marker).
    """
    project_dir = os.environ.get("CLAUDE_PROJECT_DIR")
    if project_dir and Path(project_dir).is_dir():
        return Path(project_dir).resolve()
    current = Path.cwd().resolve()
    for parent in [current] + list(current.parents):
        if (parent / ".ai").exists():
            return parent
    return current


def build_event(tool_data: dict) -> dict | None:
    """Construct the event dict for the given hook payload.

    Returns ``None`` for unknown hook events (forward-compat — silently
    ignore hooks the logger doesn't recognize).
    """
    hook_event = tool_data.get("hook_event_name", "PreToolUse")
    timestamp = datetime.now(timezone.utc).isoformat()

    common = {
        "timestamp": timestamp,
        "session_id": tool_data.get("session_id"),
        "transcript_path": tool_data.get("transcript_path"),
        "cwd": tool_data.get("cwd"),
        "foreman_session": os.environ.get("DELTA_FOREMAN_SESSION") == "1",
    }

    if hook_event == "PreToolUse":
        event = {
            **common,
            "type": "tool_use",
            "tool_name": tool_data.get("tool_name", "Unknown"),
            "tool_use_id": tool_data.get("tool_use_id"),
            "tool_input": tool_data.get("tool_input", {}),
        }
        if event["tool_name"] == "Bash":
            tool_input = event["tool_input"] if isinstance(event["tool_input"], dict) else {}
            cwd = Path(tool_data.get("cwd") or os.getcwd())
            event["writes"] = shell_writes(tool_input.get("command") or "", cwd, find_project_root())
        return event

    if hook_event == "PostToolUse":
        tool_response = tool_data.get("tool_response", {})
        is_error = False
        if isinstance(tool_response, dict):
            is_error = bool(tool_response.get("is_error", False))
        return {
            **common,
            "type": "tool_result",
            "tool_name": tool_data.get("tool_name", "Unknown"),
            "is_error": is_error,
            "tool_use_id": tool_data.get("tool_use_id"),
            "duration_ms": tool_data.get("duration_ms"),
        }

    if hook_event == "PostToolUseFailure":
        return {
            **common,
            "type": "tool_result",
            "tool_name": tool_data.get("tool_name", "Unknown"),
            "is_error": True,
            "tool_use_id": tool_data.get("tool_use_id"),
            "duration_ms": tool_data.get("duration_ms"),
        }

    if hook_event == "UserPromptSubmit":
        return {
            **common,
            "type": "user_prompt_submit",
            "prompt": tool_data.get("prompt", ""),
        }

    if hook_event == "Stop":
        return {
            **common,
            "type": "stop",
            "stop_hook_active": tool_data.get("stop_hook_active", False),
        }

    return None


def main():
    try:
        input_data = sys.stdin.read()
        if not input_data.strip():
            return

        tool_data = json.loads(input_data)
        event = build_event(tool_data)
        if event is None:
            return

        root = find_project_root()
        log_dir = root / ".claude"
        log_dir.mkdir(exist_ok=True)
        log_file = log_dir / "claude_code_events.jsonl"

        with open(log_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")

    except Exception as e:
        sys.stderr.write(f"[Log Hook Error] {e}\n")


if __name__ == "__main__":
    main()
