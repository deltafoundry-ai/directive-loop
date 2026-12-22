"""Shared path resolution and LLM response text utilities.

The environment is read on every call, and an empty variable counts as unset.
"""
import os
import re
from pathlib import Path

_OPENING_FENCE = re.compile(r"^```(?:markdown)?\n")
_CLOSING_FENCE = re.compile(r"\n```\s*\Z")


def resolve_project_root() -> Path:
    """Return ``DELTA_PROJECT_ROOT`` if set, else the working directory."""
    override = os.environ.get("DELTA_PROJECT_ROOT")
    if override:
        return Path(override)
    return Path(os.getcwd())


def resolve_blueprints_dir() -> Path:
    """Return ``DELTA_BLUEPRINTS_DIR`` if set, else ``<project root>/blueprints``."""
    override = os.environ.get("DELTA_BLUEPRINTS_DIR")
    if override:
        return Path(override)
    return resolve_project_root() / "blueprints"


def strip_markdown_fences(text: str) -> str:
    """Return the body of a fenced LLM response, without surrounding whitespace.

    Only the outer pair is removed: an opening ``` or ```markdown line and a
    closing fence that ends the text. Without both, ``text`` is returned as is.
    """
    opening = _OPENING_FENCE.match(text)
    if opening is None:
        return text
    closing = _CLOSING_FENCE.search(text, opening.end())
    if closing is None:
        return text
    return text[opening.end() : closing.start()].strip()
