import os
from pathlib import Path

import pytest

from app.core.utils import (
    resolve_blueprints_dir,
    resolve_project_root,
    strip_markdown_fences,
)


class TestResolveProjectRoot:
    def test_unset_falls_back_to_cwd(self, monkeypatch):
        monkeypatch.delenv("DELTA_PROJECT_ROOT", raising=False)
        assert resolve_project_root() == Path(os.getcwd())

    def test_empty_string_treated_as_unset(self, monkeypatch):
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "")
        assert resolve_project_root() == Path(os.getcwd())

    def test_explicit_override(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path))
        assert resolve_project_root() == tmp_path

    def test_read_on_every_call(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path / "a"))
        assert resolve_project_root() == tmp_path / "a"
        monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path / "b"))
        assert resolve_project_root() == tmp_path / "b"


class TestResolveBlueprintsDir:
    def test_unset_falls_back_to_project_root_blueprints(self, monkeypatch):
        monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
        assert resolve_blueprints_dir() == Path("/root/blueprints")

    def test_empty_string_treated_as_unset(self, monkeypatch):
        monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "")
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
        assert resolve_blueprints_dir() == resolve_project_root() / "blueprints"
        assert resolve_blueprints_dir() == Path("/root/blueprints")

    def test_explicit_override(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
        monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
        assert resolve_blueprints_dir() == tmp_path


class TestStripMarkdownFences:
    def test_no_fence_passthrough(self):
        text = "# Title\nbody"
        assert strip_markdown_fences(text) == text

    def test_unfenced_trailing_newline_byte_identical(self):
        text = "# Title\nbody\n"
        assert strip_markdown_fences(text) == text

    def test_markdown_fence_stripped(self):
        assert strip_markdown_fences("```markdown\n# Title\nbody\n```") == "# Title\nbody"

    def test_plain_fence_stripped(self):
        assert strip_markdown_fences("```\nbody\n```") == "body"

    def test_whitespace_inside_fences_stripped(self):
        text = "```markdown\n  # Title\nbody\n\n```"
        assert strip_markdown_fences(text) == "# Title\nbody"

    def test_closing_fence_followed_by_newline(self):
        assert strip_markdown_fences("```\nbody\n```\n") == "body"

    def test_empty_fenced_block_unchanged(self):
        assert strip_markdown_fences("```\n```") == "```\n```"

    def test_inline_fences_unchanged(self):
        text = "```markdown hello```"
        assert strip_markdown_fences(text) == text

    @pytest.mark.parametrize(
        "text",
        ["```markdown\nbody without close", "body without open\n```"],
    )
    def test_mismatched_fences_unchanged(self, text):
        assert strip_markdown_fences(text) == text

    def test_other_language_opening_unchanged(self):
        text = "```python\nprint(1)\n```"
        assert strip_markdown_fences(text) == text

    def test_opening_fence_with_trailing_text_unchanged(self):
        text = "```markdown hello\nworld\n```"
        assert strip_markdown_fences(text) == text

    def test_interior_fences_preserved(self):
        text = "```markdown\n# Doc\n```python\nprint(1)\n```\nafter\n```"
        assert (
            strip_markdown_fences(text)
            == "# Doc\n```python\nprint(1)\n```\nafter"
        )
