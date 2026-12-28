"""Shared path and text utilities."""

import os
import re
from pathlib import Path

_OPENING_FENCE = re.compile(r"^```(?:markdown)?\n")
_CLOSING_FENCE = re.compile(r"\n```\s*\Z")


def resolve_project_root() -> Path:
    """Return DELTA_PROJECT_ROOT, or the working directory when unset or empty."""
    override = os.getenv("DELTA_PROJECT_ROOT")
    if override:
        return Path(override)
    return Path(os.getcwd())


def resolve_blueprints_dir() -> Path:
    """Return DELTA_BLUEPRINTS_DIR, or <project root>/blueprints when unset or empty."""
    override = os.getenv("DELTA_BLUEPRINTS_DIR")
    if override:
        return Path(override)
    return resolve_project_root() / "blueprints"


def strip_markdown_fences(text: str) -> str:
    """Return the body of a fenced response, or `text` unchanged when it is not one.

    Only a plain or `markdown` fence that opens and closes the whole text is removed.
    """
    opening = _OPENING_FENCE.match(text)
    if opening is None:
        return text
    closing = _CLOSING_FENCE.search(text, opening.end())
    if closing is None:
        return text
    return text[opening.end() : closing.start()].strip()
