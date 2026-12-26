"""Tests for app.core.utils."""
import os
from pathlib import Path

import pytest

from app.core import config_loader, utils
from app.core.utils import resolve_blueprints_dir, resolve_project_root, strip_markdown_fences


class TestResolveProjectRoot:
    def test_honors_env(self, monkeypatch):
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "/some/root")
        assert resolve_project_root() == Path("/some/root")

    def test_unset_falls_back_to_cwd(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DELTA_PROJECT_ROOT", raising=False)
        monkeypatch.chdir(tmp_path)
        assert resolve_project_root() == Path(os.getcwd())
        assert resolve_project_root() == tmp_path.resolve()

    def test_empty_string_is_unset(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "")
        monkeypatch.chdir(tmp_path)
        assert resolve_project_root() == Path(os.getcwd())
        assert resolve_project_root().is_absolute()

    def test_read_on_every_call(self, monkeypatch):
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "/first")
        assert resolve_project_root() == Path("/first")
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "/second")
        assert resolve_project_root() == Path("/second")


class TestResolveBlueprintsDir:
    def test_honors_env(self, monkeypatch):
        monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "/some/blueprints")
        assert resolve_blueprints_dir() == Path("/some/blueprints")

    def test_unset_falls_back_to_project_root_blueprints(self, monkeypatch):
        monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
        assert resolve_blueprints_dir() == Path("/root/blueprints")

    def test_empty_string_is_unset(self, monkeypatch):
        monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "")
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
        assert resolve_blueprints_dir() == Path("/root/blueprints")

    def test_read_on_every_call(self, monkeypatch):
        monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "/a")
        assert resolve_blueprints_dir() == Path("/a")
        monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "/b")
        assert resolve_blueprints_dir() == Path("/b")
        monkeypatch.delenv("DELTA_BLUEPRINTS_DIR")
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "/c")
        assert resolve_blueprints_dir() == Path("/c/blueprints")

    def test_single_source_definition(self):
        assert config_loader.resolve_blueprints_dir is utils.resolve_blueprints_dir


class TestStripMarkdownFences:
    def test_no_fence_passthrough(self):
        assert strip_markdown_fences("# Title\nbody") == "# Title\nbody"

    def test_markdown_fence_stripped(self):
        assert strip_markdown_fences("```markdown\n# Title\nbody\n```") == "# Title\nbody"

    def test_plain_fence_stripped(self):
        assert strip_markdown_fences("```\n# Title\nbody\n```") == "# Title\nbody"

    def test_body_whitespace_stripped(self):
        assert strip_markdown_fences("```markdown\n  # Title\nbody\n\n```") == "# Title\nbody"

    def test_unfenced_trailing_newline_byte_identical(self):
        text = "plain text\n"
        assert strip_markdown_fences(text) == text

    def test_interior_fences_preserved(self):
        text = "```markdown\nintro\n```python\nprint(1)\n```\noutro\n```"
        assert strip_markdown_fences(text) == "intro\n```python\nprint(1)\n```\noutro"

    def test_only_opening_fence_unchanged(self):
        text = "```markdown\nbody without closing"
        assert strip_markdown_fences(text) == text

    def test_only_closing_fence_unchanged(self):
        text = "body without opening\n```"
        assert strip_markdown_fences(text) == text

    def test_other_language_opening_unchanged(self):
        text = "```python\nprint(1)\n```"
        assert strip_markdown_fences(text) == text

    def test_opening_not_followed_by_newline_unchanged(self):
        text = "```markdown hello\nworld\n```"
        assert strip_markdown_fences(text) == text

    def test_inline_fences_unchanged(self):
        text = "```markdown hello```"
        assert strip_markdown_fences(text) == text

    def test_closing_fence_followed_by_newline(self):
        assert strip_markdown_fences("```\nbody\n```\n") == "body"

    def test_empty_fenced_block_unchanged(self):
        text = "```\n```"
        assert strip_markdown_fences(text) == text
