import os
from pathlib import Path

import pytest

from app.core.utils import (
    resolve_blueprints_dir,
    resolve_project_root,
    strip_markdown_fences,
)


def test_project_root_unset_falls_back_to_cwd(monkeypatch):
    monkeypatch.delenv("DELTA_PROJECT_ROOT", raising=False)
    assert resolve_project_root() == Path(os.getcwd())


def test_blueprints_dir_unset_falls_back_to_root(monkeypatch):
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
    assert resolve_blueprints_dir() == Path("/root/blueprints")


def test_project_root_empty_string_is_unset(monkeypatch):
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "")
    assert resolve_project_root() == Path(os.getcwd())


def test_blueprints_dir_empty_string_is_unset(monkeypatch):
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "")
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
    assert resolve_blueprints_dir() == Path("/root/blueprints")


def test_project_root_explicit(monkeypatch):
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/custom/root")
    assert resolve_project_root() == Path("/custom/root")


def test_blueprints_dir_explicit(monkeypatch):
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "/custom/blueprints")
    assert resolve_blueprints_dir() == Path("/custom/blueprints")


def test_env_read_on_every_call(monkeypatch):
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/a")
    assert resolve_project_root() == Path("/a")
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/b")
    assert resolve_project_root() == Path("/b")


def test_fence_no_fence_passthrough():
    assert strip_markdown_fences("# Title\nbody") == "# Title\nbody"


def test_fence_markdown():
    assert strip_markdown_fences("```markdown\n# Title\nbody\n```") == "# Title\nbody"


def test_fence_plain():
    assert strip_markdown_fences("```\n# Title\nbody\n```") == "# Title\nbody"


def test_fence_body_whitespace_stripped():
    assert strip_markdown_fences("```markdown\n  # Title\nbody\n\n```") == "# Title\nbody"


def test_fence_unfenced_trailing_newline_intact():
    assert strip_markdown_fences("hello\nworld\n") == "hello\nworld\n"


def test_fence_interior_fences_preserved():
    text = "```markdown\n# T\n```python\nprint(1)\n```\nend\n```"
    assert strip_markdown_fences(text) == "# T\n```python\nprint(1)\n```\nend"


@pytest.mark.parametrize("text", ["```markdown\nbody", "body\n```", "```\nbody"])
def test_fence_single_anchor_unchanged(text):
    assert strip_markdown_fences(text) == text


@pytest.mark.parametrize(
    "text", ["```python\nprint(1)\n```", "```markdown hello\nworld\n```"]
)
def test_fence_other_language_unchanged(text):
    assert strip_markdown_fences(text) == text


def test_fence_closing_followed_by_newline():
    assert strip_markdown_fences("```\nbody\n```\n") == "body"


def test_fence_empty_block_unchanged():
    assert strip_markdown_fences("```\n```") == "```\n```"


def test_fence_inline_markers_unchanged():
    text = "```markdown hello```"
    assert strip_markdown_fences(text) == text
