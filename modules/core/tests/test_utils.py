"""Tests for path resolution and fence stripping in ``app.core.utils``."""

import os
from pathlib import Path

from app.core import config_loader, utils
from app.core.utils import (
    resolve_blueprints_dir,
    resolve_project_root,
    strip_markdown_fences,
)


def test_project_root_honors_env_var(monkeypatch):
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/somewhere/project")

    assert resolve_project_root() == Path("/somewhere/project")


def test_project_root_falls_back_to_cwd_when_unset(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DELTA_PROJECT_ROOT", raising=False)

    assert resolve_project_root() == Path(os.getcwd())
    assert resolve_project_root() == tmp_path.resolve()


def test_project_root_treats_empty_env_var_as_unset(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "")

    assert resolve_project_root() == tmp_path.resolve()


def test_blueprints_dir_honors_env_var(monkeypatch):
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "/elsewhere/blueprints")

    assert resolve_blueprints_dir() == Path("/elsewhere/blueprints")


def test_blueprints_dir_falls_back_under_project_root_when_unset(monkeypatch):
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)

    assert resolve_blueprints_dir() == Path("/root/blueprints")


def test_blueprints_dir_treats_empty_env_var_as_unset(monkeypatch):
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "")

    assert resolve_blueprints_dir() == Path("/root/blueprints")


def test_env_vars_are_read_on_every_call(monkeypatch):
    for name in ("first", "second"):
        monkeypatch.setenv("DELTA_PROJECT_ROOT", f"/{name}/root")
        monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", f"/{name}/blueprints")

        assert resolve_project_root() == Path(f"/{name}/root")
        assert resolve_blueprints_dir() == Path(f"/{name}/blueprints")


def test_config_loader_shares_the_one_blueprints_resolver():
    assert config_loader.resolve_blueprints_dir is utils.resolve_blueprints_dir


def test_strip_passes_unfenced_text_through():
    assert strip_markdown_fences("# Title\nbody") == "# Title\nbody"


def test_strip_removes_markdown_fence():
    assert strip_markdown_fences("```markdown\n# Title\n```") == "# Title"


def test_strip_removes_plain_fence():
    assert strip_markdown_fences("```\n# Title\n```") == "# Title"


def test_strip_trims_whitespace_inside_the_fences():
    fenced = "```markdown\n  # Title\nbody\n\n```"

    assert strip_markdown_fences(fenced) == "# Title\nbody"


def test_strip_keeps_trailing_newline_of_unfenced_text():
    assert strip_markdown_fences("# Title\nbody\n") == "# Title\nbody\n"


def test_strip_preserves_interior_fences():
    body = "Intro\n```python\nx = 1\n```\nOutro"

    assert strip_markdown_fences(f"```markdown\n{body}\n```") == body


def test_strip_ignores_opening_fence_without_closing_fence():
    text = "```markdown\n# Title"

    assert strip_markdown_fences(text) == text


def test_strip_ignores_closing_fence_without_opening_fence():
    text = "# Title\n```"

    assert strip_markdown_fences(text) == text


def test_strip_ignores_other_opening_fences():
    for text in ("```python\nprint(1)\n```", "```markdown hello\nworld\n```"):
        assert strip_markdown_fences(text) == text


def test_strip_allows_newline_after_closing_fence():
    assert strip_markdown_fences("```\nbody\n```\n") == "body"


def test_strip_treats_inline_fence_markers_as_content():
    for text in ("```markdown hello```", "```\nbody```"):
        assert strip_markdown_fences(text) == text


def test_strip_leaves_empty_fenced_block_unchanged():
    assert strip_markdown_fences("```\n```") == "```\n```"
