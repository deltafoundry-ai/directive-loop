import os
from pathlib import Path

import pytest

from app.core import config_loader, utils
from app.core.utils import (
    resolve_blueprints_dir,
    resolve_project_root,
    strip_markdown_fences,
)


# ------------------------------------------------------- path resolution


def test_project_root_honors_env(monkeypatch):
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/some/root")
    assert resolve_project_root() == Path("/some/root")


def test_project_root_unset_falls_back_to_cwd(monkeypatch, tmp_path):
    monkeypatch.delenv("DELTA_PROJECT_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    assert resolve_project_root() == Path(os.getcwd())
    assert resolve_project_root() == tmp_path.resolve()


def test_project_root_empty_string_falls_back_to_cwd(monkeypatch, tmp_path):
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "")
    monkeypatch.chdir(tmp_path)
    assert resolve_project_root() == Path(os.getcwd())
    assert resolve_project_root().is_absolute()


def test_project_root_read_on_every_call(monkeypatch):
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/first")
    assert resolve_project_root() == Path("/first")
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/second")
    assert resolve_project_root() == Path("/second")


def test_blueprints_dir_honors_env(monkeypatch):
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "/bp")
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
    assert resolve_blueprints_dir() == Path("/bp")


def test_blueprints_dir_unset_falls_back_to_project_root(monkeypatch):
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
    assert resolve_blueprints_dir() == Path("/root/blueprints")


def test_blueprints_dir_empty_string_falls_back(monkeypatch):
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "")
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
    assert resolve_blueprints_dir() == Path("/root/blueprints")


def test_blueprints_dir_unset_and_root_unset_uses_cwd(monkeypatch, tmp_path):
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.delenv("DELTA_PROJECT_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    assert resolve_blueprints_dir() == Path(os.getcwd()) / "blueprints"


def test_blueprints_dir_single_definition():
    assert config_loader.resolve_blueprints_dir is utils.resolve_blueprints_dir


# ------------------------------------------------------- strip_markdown_fences


def test_no_fence_pass_through():
    assert strip_markdown_fences("# Title\nbody") == "# Title\nbody"


def test_markdown_opening_fence():
    assert strip_markdown_fences("```markdown\n# Title\nbody\n```") == "# Title\nbody"


def test_plain_opening_fence():
    assert strip_markdown_fences("```\n# Title\nbody\n```") == "# Title\nbody"


def test_whitespace_inside_fences_is_stripped():
    assert strip_markdown_fences("```markdown\n  # Title\nbody\n\n```") == "# Title\nbody"
    assert strip_markdown_fences("```markdown\n# Title\nbody\n```") == "# Title\nbody"


def test_unfenced_trailing_newline_byte_identical():
    text = "# Title\nbody\n"
    assert strip_markdown_fences(text) == text


def test_interior_fences_preserved():
    text = "```markdown\nintro\n```python\nprint(1)\n```\noutro\n```"
    assert strip_markdown_fences(text) == "intro\n```python\nprint(1)\n```\noutro"


@pytest.mark.parametrize(
    "text",
    [
        "```markdown\n# Title\nbody",  # only opening
        "# Title\nbody\n```",  # only closing
    ],
)
def test_mismatched_fences_unchanged(text):
    assert strip_markdown_fences(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "```python\nprint(1)\n```",
        "```markdown hello\nworld\n```",
    ],
)
def test_other_opening_fence_unchanged(text):
    assert strip_markdown_fences(text) == text


def test_closing_fence_followed_by_newline():
    assert strip_markdown_fences("```\nbody\n```\n") == "body"


def test_inline_fence_is_content():
    text = "```markdown hello```"
    assert strip_markdown_fences(text) == text


def test_empty_fenced_block_unchanged():
    assert strip_markdown_fences("```\n```") == "```\n```"
