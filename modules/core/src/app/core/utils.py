"""Shared utilities: environment-aware path resolution and Markdown fence stripping."""
import os
import re
from pathlib import Path

_OPENING_FENCE = re.compile(r"^```(?:markdown)?\n")
_CLOSING_FENCE = re.compile(r"\n```\s*\Z")


def resolve_project_root() -> Path:
    """Return the project root: ``DELTA_PROJECT_ROOT`` if set and non-empty, else the cwd.

    The environment is read on every call; nothing is cached.
    """
    override = os.environ.get("DELTA_PROJECT_ROOT")
    if override:
        return Path(override)
    return Path(os.getcwd())


def resolve_blueprints_dir() -> Path:
    """Return the blueprints directory: ``DELTA_BLUEPRINTS_DIR`` if set and non-empty,
    else ``resolve_project_root() / "blueprints"``.

    The environment is read on every call; nothing is cached.
    """
    override = os.environ.get("DELTA_BLUEPRINTS_DIR")
    if override:
        return Path(override)
    return resolve_project_root() / "blueprints"


def strip_markdown_fences(text: str) -> str:
    """Strip one outermost ```` ``` ```` / ```` ```markdown ```` fence pair from ``text``.

    Strips only when ``text`` begins with a line-anchored opening fence
    (``^```(?:markdown)?\\n``) AND ends with a line-anchored closing fence
    (``\\n```\\s*\\Z``), the latter searched from the end of the opening match. The body
    between them is returned ``.strip()``-ed; interior fences are left untouched. If either
    anchor is absent, ``text`` is returned unchanged.
    """
    opening = _OPENING_FENCE.match(text)
    if opening is None:
        return text
    closing = _CLOSING_FENCE.search(text, opening.end())
    if closing is None:
        return text
    return text[opening.end():closing.start()].strip()
