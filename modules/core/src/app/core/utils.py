"""Shared utilities: path resolution and Markdown fence stripping."""
import os
import re
from pathlib import Path

_OPENING_FENCE = re.compile(r"^```(?:markdown)?\n")
_CLOSING_FENCE = re.compile(r"\n```\s*\Z")


def resolve_project_root() -> Path:
    """Return DELTA_PROJECT_ROOT if set and non-empty, else the current directory."""
    override = os.environ.get("DELTA_PROJECT_ROOT")
    if override:
        return Path(override)
    return Path(os.getcwd())


def resolve_blueprints_dir() -> Path:
    """Return DELTA_BLUEPRINTS_DIR if set and non-empty, else <project root>/blueprints."""
    override = os.environ.get("DELTA_BLUEPRINTS_DIR")
    if override:
        return Path(override)
    return resolve_project_root() / "blueprints"


def strip_markdown_fences(text: str) -> str:
    """Strip the outermost Markdown code fences from an LLM response.

    Strips only when the text begins with an opening fence line (```` ``` ```` or
    ```` ```markdown ````) AND ends with a closing fence; otherwise returns ``text`` unchanged.
    The extracted body is ``.strip()``-ed. Interior fences are preserved.
    """
    opening = _OPENING_FENCE.match(text)
    if opening is None:
        return text
    closing = _CLOSING_FENCE.search(text, opening.end())
    if closing is None:
        return text
    return text[opening.end():closing.start()].strip()
