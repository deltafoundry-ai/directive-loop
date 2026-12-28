"""Tests for path resolution and Markdown fence stripping."""

import os
from pathlib import Path

import pytest

from app.core.utils import (
    resolve_blueprints_dir,
    resolve_project_root,
    strip_markdown_fences,
)

# --- fence stripping ---


def test_text_without_fences_passes_through():
    assert strip_markdown_fences("# Title\nbody") == "# Title\nbody"


def test_markdown_fence_is_stripped():
    assert strip_markdown_fences("```markdown\n# Title\nbody\n```") == "# Title\nbody"


def test_plain_fence_is_stripped():
    assert strip_markdown_fences("```\n# Title\nbody\n```") == "# Title\nbody"


def test_whitespace_inside_the_fences_is_stripped():
    assert strip_markdown_fences("```markdown\n  # Title\nbody\n\n```") == "# Title\nbody"


@pytest.mark.parametrize(
    "text",
    ["# Title\nbody\n", "\n  # Title\nbody  \n\n"],
)
def test_unfenced_input_is_returned_byte_identical(text):
    assert strip_markdown_fences(text) == text


def test_interior_fences_are_preserved():
    text = "```markdown\nintro\n```python\nx = 1\n```\noutro\n```"

    assert strip_markdown_fences(text) == "intro\n```python\nx = 1\n```\noutro"


@pytest.mark.parametrize(
    "text",
    [
        "```markdown\nbody",
        "```\nbody\n",
        "body\n```",
        "intro\n```\nbody\n```",
        "```\nbody\n```\noutro",
        "```\nbody```",
    ],
)
def test_missing_anchor_returns_input_unchanged(text):
    assert strip_markdown_fences(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "```python\nprint(1)\n```",
        "```markdown hello\nworld\n```",
        "```markdown hello```",
    ],
)
def test_other_opening_fence_returns_input_unchanged(text):
    assert strip_markdown_fences(text) == text


def test_newline_after_the_closing_fence_is_absorbed():
    assert strip_markdown_fences("```\nbody\n```\n") == "body"


def test_empty_fenced_block_returns_input_unchanged():
    assert strip_markdown_fences("```\n```") == "```\n```"


# --- path resolution ---


def test_project_root_honors_the_env_var_on_every_call(monkeypatch):
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/first")
    assert resolve_project_root() == Path("/first")

    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/second")
    assert resolve_project_root() == Path("/second")


def test_unset_project_root_is_the_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DELTA_PROJECT_ROOT", raising=False)

    assert resolve_project_root() == Path(os.getcwd())
    assert resolve_project_root() == tmp_path.resolve()


def test_empty_project_root_is_treated_as_unset(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "")

    assert resolve_project_root() == tmp_path.resolve()


def test_blueprints_dir_honors_the_env_var_on_every_call(monkeypatch):
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "/first")
    assert resolve_blueprints_dir() == Path("/first")

    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "/second")
    assert resolve_blueprints_dir() == Path("/second")


def test_unset_blueprints_dir_follows_the_project_root_on_every_call(monkeypatch):
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
    assert resolve_blueprints_dir() == Path("/root/blueprints")

    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/other")
    assert resolve_blueprints_dir() == Path("/other/blueprints")


def test_empty_blueprints_dir_is_treated_as_unset(monkeypatch):
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "")
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")

    assert resolve_blueprints_dir() == Path("/root/blueprints")


def test_blueprints_dir_with_nothing_set_is_under_the_working_directory(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.delenv("DELTA_PROJECT_ROOT", raising=False)

    assert resolve_blueprints_dir() == tmp_path.resolve() / "blueprints"
