import os
from pathlib import Path

import pytest

from app.core.utils import resolve_blueprints_dir, resolve_project_root, strip_markdown_fences


class TestResolveProjectRoot:
    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "/some/root")
        assert resolve_project_root() == Path("/some/root")

    def test_unset_falls_back_to_cwd(self, monkeypatch):
        monkeypatch.delenv("DELTA_PROJECT_ROOT", raising=False)
        assert resolve_project_root() == Path(os.getcwd())

    def test_empty_string_falls_back_to_cwd(self, monkeypatch):
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "")
        assert resolve_project_root() == Path(os.getcwd())

    def test_read_on_every_call(self, monkeypatch):
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "/first")
        assert resolve_project_root() == Path("/first")
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "/second")
        assert resolve_project_root() == Path("/second")


class TestResolveBlueprintsDir:
    def test_env_override_wins_over_project_root(self, monkeypatch):
        monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "/bp")
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
        assert resolve_blueprints_dir() == Path("/bp")

    def test_unset_falls_back_to_project_root_blueprints(self, monkeypatch):
        monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
        assert resolve_blueprints_dir() == Path("/root/blueprints")

    def test_empty_string_falls_back(self, monkeypatch):
        monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "")
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
        assert resolve_blueprints_dir() == Path("/root/blueprints")

    def test_empty_project_root_and_unset_blueprints_uses_cwd(self, monkeypatch):
        monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "")
        assert resolve_blueprints_dir() == Path(os.getcwd()) / "blueprints"

    def test_read_on_every_call(self, monkeypatch):
        monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "/a")
        assert resolve_blueprints_dir() == Path("/a")
        monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "/b")
        assert resolve_blueprints_dir() == Path("/b")


class TestStripMarkdownFences:
    def test_no_fence_pass_through(self):
        assert strip_markdown_fences("plain text") == "plain text"

    def test_markdown_fence(self):
        assert strip_markdown_fences("```markdown\n# Title\nbody\n```") == "# Title\nbody"

    def test_plain_fence(self):
        assert strip_markdown_fences("```\nbody\n```") == "body"

    def test_whitespace_inside_fences(self):
        assert strip_markdown_fences("```markdown\n  # Title\nbody\n\n```") == "# Title\nbody"

    def test_unfenced_trailing_newline_byte_identical(self):
        text = "plain text\n"
        assert strip_markdown_fences(text) == text

    def test_interior_fences_preserved(self):
        text = "```markdown\nintro\n```python\nprint(1)\n```\noutro\n```"
        assert strip_markdown_fences(text) == "intro\n```python\nprint(1)\n```\noutro"

    @pytest.mark.parametrize("text", ["```\nbody", "body\n```", "```markdown\nbody"])
    def test_single_anchor_unchanged(self, text):
        assert strip_markdown_fences(text) == text

    @pytest.mark.parametrize(
        "text", ["```python\nprint(1)\n```", "```markdown hello\nworld\n```"]
    )
    def test_other_opening_fence_unchanged(self, text):
        assert strip_markdown_fences(text) == text

    def test_closing_fence_followed_by_newline(self):
        assert strip_markdown_fences("```\nbody\n```\n") == "body"

    def test_empty_fenced_block_unchanged(self):
        assert strip_markdown_fences("```\n```") == "```\n```"

    def test_inline_fences_unchanged(self):
        text = "```markdown hello```"
        assert strip_markdown_fences(text) == text
