"""Shared utilities: project-root and blueprints-directory resolution."""
import os
import re
from pathlib import Path


def resolve_project_root() -> Path:
    """Return DELTA_PROJECT_ROOT if set and non-empty, else the cwd."""
    override = os.environ.get("DELTA_PROJECT_ROOT")
    if override:
        return Path(override)
    return Path(os.getcwd())


def resolve_blueprints_dir() -> Path:
    """Return DELTA_BLUEPRINTS_DIR if set and non-empty, else <project_root>/blueprints."""
    override = os.environ.get("DELTA_BLUEPRINTS_DIR")
    if override:
        return Path(override)
    return resolve_project_root() / "blueprints"


_OPENING_FENCE = re.compile(r"^```(?:markdown)?\n")
_CLOSING_FENCE = re.compile(r"\n```\s*\Z")


def strip_markdown_fences(text: str) -> str:
    """Strip an outermost line-anchored Markdown fence pair; return ``text`` unchanged otherwise."""
    opening = _OPENING_FENCE.match(text)
    if opening is None:
        return text
    closing = _CLOSING_FENCE.search(text, opening.end())
    if closing is None:
        return text
    return text[opening.end():closing.start()].strip()
