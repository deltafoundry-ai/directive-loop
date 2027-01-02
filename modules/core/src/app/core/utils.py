"""Shared utilities: project path resolution and markdown fence stripping."""

import os
import re
from pathlib import Path

_OPENING_FENCE = re.compile(r"^```(?:markdown)?\n")
_CLOSING_FENCE = re.compile(r"\n```\s*\Z")


def resolve_project_root() -> Path:
    """Return ``DELTA_PROJECT_ROOT`` when set and non-empty, else the current directory."""
    override = os.environ.get("DELTA_PROJECT_ROOT")
    if override:
        return Path(override)
    return Path(os.getcwd())


def resolve_blueprints_dir() -> Path:
    """Return ``DELTA_BLUEPRINTS_DIR`` when set and non-empty, else ``<root>/blueprints``."""
    override = os.environ.get("DELTA_BLUEPRINTS_DIR")
    if override:
        return Path(override)
    return resolve_project_root() / "blueprints"


def strip_markdown_fences(text: str) -> str:
    """Return the stripped body of ``text`` when one outer fence pair wraps it.

    The opening fence is ```` ``` ```` or ```` ```markdown ```` on its own line,
    and the closing fence starts a line and ends the text. When either is
    missing, ``text`` is returned unchanged.
    """
    opening = _OPENING_FENCE.match(text)
    if opening is None:
        return text
    closing = _CLOSING_FENCE.search(text, opening.end())
    if closing is None:
        return text
    return text[opening.end() : closing.start()].strip()
