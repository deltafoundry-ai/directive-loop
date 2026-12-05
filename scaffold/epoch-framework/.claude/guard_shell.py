#!/usr/bin/env python3
"""
Blocking PreToolUse guard for the Bash tool.

Refuses two kinds of command:
- Python run on the host: `python`/`python3`, also behind `env`, `timeout` or
  `poetry run`, and inside `bash -c`.
- A command that reads standard input when nothing feeds it: `cat` with no file
  operand (or `-`), `tee`, or a shell given no script, with no pipe, input
  redirection, heredoc or here-string. The call would wait until the Bash tool
  times out.

Exit code 2 blocks the call and returns stderr to the agent. A command inside
`docker compose exec` runs in the container and is not checked. A command the
guard cannot parse is allowed; the shell rejects it too.

A shell write into the tree is allowed. `log_event.py` records each file a
command writes by name, and this guard reads commands with that hook's parser.

The guard is off when its own environment sets `DELTA_SHELL_GUARD=off`. That is
the environment of the Claude Code session, so it is set when the session is
started, and no Bash command can set it.
"""

import importlib.util
import json
import os
import re
import sys
from pathlib import Path

_PYTHON_RE = re.compile(r"^(?:python|pypy)(?:\d+(?:\.\d+)*)?$")
_PYTHON_FIX = "Run Python only in the container: docker compose exec -T delta python ... < /dev/null"
_STDIN_FIX = "Give it its input: a file, a pipe, a heredoc or `< /dev/null`"


def _load_parser():
    path = Path(__file__).resolve().with_name("log_event.py")
    spec = importlib.util.spec_from_file_location("_guard_shell_parser", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_parser = _load_parser()


def _waits_on_stdin(step) -> bool:
    if step.fed:
        return False
    operands = [a for a in step.args if a == "-" or not a.startswith("-")]
    if step.name == "cat":
        return not operands or "-" in operands
    if step.name == "tee":
        return True
    if step.name in _parser.SHELLS:
        return not operands and not any(_parser.SHELL_COMMAND_FLAG_RE.match(a) for a in step.args)
    return False


def check(command: str) -> str | None:
    """Return why `command` is refused, or None when it is allowed."""
    try:
        steps = list(_parser.walk(command, Path(".")))
    except ValueError:
        return None
    for step in steps:
        if _PYTHON_RE.match(step.name):
            return f"host Python (`{step.name}`). {_PYTHON_FIX}"
        if _waits_on_stdin(step):
            return (
                f"`{step.name}` reads standard input and nothing feeds it, so the call would wait "
                f"until the tool times out. {_STDIN_FIX}"
            )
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
    reason = check((payload.get("tool_input") or {}).get("command") or "")
    if reason is None:
        return 0
    sys.stderr.write(f"Blocked by .claude/guard_shell.py: {reason}\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
