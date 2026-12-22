"""Tests for path resolution and Markdown fence stripping."""
import os
from pathlib import Path

import pytest

from app.core import config_loader, utils
from app.core.utils import (
    resolve_blueprints_dir,
    resolve_project_root,
    strip_markdown_fences,
)


@pytest.fixture
def clean_env(tmp_path, monkeypatch):
    """Remove both overrides and run from ``tmp_path``."""
    monkeypatch.delenv("DELTA_PROJECT_ROOT", raising=False)
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_project_root_falls_back_to_the_working_directory(clean_env):
    assert resolve_project_root() == Path(os.getcwd())
    assert resolve_project_root() == clean_env


def test_blueprints_dir_falls_back_under_the_project_root(clean_env, monkeypatch):
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")

    assert resolve_blueprints_dir() == Path("/root/blueprints")


def test_overrides_win_and_are_read_on_every_call(clean_env, monkeypatch):
    for name in ("first", "second"):
        monkeypatch.setenv("DELTA_PROJECT_ROOT", f"/{name}")
        assert resolve_project_root() == Path(f"/{name}")

        monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", f"/{name}-blueprints")
        assert resolve_blueprints_dir() == Path(f"/{name}-blueprints")


def test_empty_variables_count_as_unset(clean_env, monkeypatch):
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "")
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "")

    assert resolve_project_root() == clean_env
    assert resolve_blueprints_dir() == clean_env / "blueprints"

    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
    assert resolve_blueprints_dir() == Path("/root/blueprints")


def test_config_loader_shares_the_single_definition():
    assert config_loader.resolve_blueprints_dir is utils.resolve_blueprints_dir


@pytest.mark.parametrize(
    "text, expected",
    [
        pytest.param("```markdown\n# Title\nbody\n```", "# Title\nbody", id="markdown-fence"),
        pytest.param("```\n# Title\nbody\n```", "# Title\nbody", id="plain-fence"),
        pytest.param(
            "```markdown\n  # Title\nbody\n\n```", "# Title\nbody", id="inner-whitespace"
        ),
        pytest.param("```\nbody\n```\n", "body", id="newline-after-closing-fence"),
        pytest.param(
            "```markdown\n# T\n\n```python\nprint(1)\n```\n\nend\n```",
            "# T\n\n```python\nprint(1)\n```\n\nend",
            id="interior-fences",
        ),
    ],
)
def test_outer_fences_are_stripped(text, expected):
    assert strip_markdown_fences(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("# Title\n\nbody", id="no-fence"),
        pytest.param("# Title\nbody\n", id="unfenced-trailing-newline"),
        pytest.param("```markdown\n# Title\nbody\n", id="opening-only"),
        pytest.param("# Title\nbody\n```", id="closing-only"),
        pytest.param("```python\nprint(1)\n```", id="other-language"),
        pytest.param("```markdown hello\nworld\n```", id="text-after-opening-fence"),
        pytest.param("```\n```", id="empty-block"),
        pytest.param("```markdown hello```", id="inline-markers"),
        pytest.param("intro\n```\nbody\n```", id="fence-not-at-start"),
        pytest.param("```\nbody\n```\noutro", id="fence-not-at-end"),
    ],
)
def test_input_without_both_anchors_is_returned_unchanged(text):
    assert strip_markdown_fences(text) == text
