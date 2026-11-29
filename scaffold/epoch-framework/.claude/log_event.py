#!/usr/bin/env python3
"""
Centralized Event Logger for Claude Code Hooks.

Finds project root and writes to canonical claude_code_events.jsonl
regardless of current working directory. The Foreman calculates duration
by measuring the delta between consecutive event timestamps.

Handles five hook events:
- PreToolUse  → writes type="tool_use" with tool_input and tool_use_id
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
import sys
import json
from pathlib import Path
from datetime import datetime, timezone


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
        return {
            **common,
            "type": "tool_use",
            "tool_name": tool_data.get("tool_name", "Unknown"),
            "tool_use_id": tool_data.get("tool_use_id"),
            "tool_input": tool_data.get("tool_input", {}),
        }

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
