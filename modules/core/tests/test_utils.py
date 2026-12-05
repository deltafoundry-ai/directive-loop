import os
from pathlib import Path

from app.core.utils import resolve_blueprints_dir, resolve_project_root, strip_markdown_fences


# --- Path resolution --------------------------------------------------------------------------


def test_project_root_unset_falls_back_to_cwd(monkeypatch):
    monkeypatch.delenv("DELTA_PROJECT_ROOT", raising=False)
    assert resolve_project_root() == Path(os.getcwd())


def test_project_root_empty_string_falls_back_to_cwd(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "")
    assert resolve_project_root() == Path(os.getcwd())
    assert resolve_project_root().is_absolute()


def test_project_root_explicit(monkeypatch, tmp_path):
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path))
    assert resolve_project_root() == Path(tmp_path)


def test_blueprints_dir_unset_falls_back_to_root_blueprints(monkeypatch):
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
    assert resolve_blueprints_dir() == Path("/root/blueprints")


def test_blueprints_dir_empty_string_falls_back(monkeypatch):
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "")
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
    assert resolve_blueprints_dir() == Path("/root/blueprints")


def test_blueprints_dir_explicit(monkeypatch, tmp_path):
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(tmp_path))
    assert resolve_blueprints_dir() == Path(tmp_path)


def test_env_vars_read_on_every_call(monkeypatch, tmp_path):
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    first, second = tmp_path / "a", tmp_path / "b"
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(first))
    assert resolve_project_root() == first
    assert resolve_blueprints_dir() == first / "blueprints"
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(second))
    assert resolve_project_root() == second
    assert resolve_blueprints_dir() == second / "blueprints"
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(first))
    assert resolve_blueprints_dir() == first
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", str(second))
    assert resolve_blueprints_dir() == second


# --- strip_markdown_fences --------------------------------------------------------------------


def test_fence_no_fence_passthrough():
    assert strip_markdown_fences("plain text") == "plain text"


def test_fence_markdown():
    assert strip_markdown_fences("```markdown\ncontent\n```") == "content"


def test_fence_plain():
    assert strip_markdown_fences("```\ncontent\n```") == "content"


def test_fence_body_whitespace_stripped():
    assert strip_markdown_fences("```markdown\n  # Title\nbody\n\n```") == "# Title\nbody"


def test_fence_unfenced_trailing_newline_intact():
    assert strip_markdown_fences("plain text\n") == "plain text\n"


def test_fence_interior_fences_preserved():
    text = "```markdown\nintro\n```json\n{}\n```\noutro\n```"
    assert strip_markdown_fences(text) == "intro\n```json\n{}\n```\noutro"


def test_fence_only_opening_unchanged():
    text = "```markdown\ncontent"
    assert strip_markdown_fences(text) == text


def test_fence_only_closing_unchanged():
    text = "content\n```"
    assert strip_markdown_fences(text) == text


def test_fence_other_language_unchanged():
    text = "```python\nprint(1)\n```"
    assert strip_markdown_fences(text) == text


def test_fence_inline_text_after_tag_unchanged():
    text = "```markdown hello\nworld\n```"
    assert strip_markdown_fences(text) == text


def test_fence_inline_single_line_unchanged():
    text = "```markdown hello```"
    assert strip_markdown_fences(text) == text


def test_fence_closing_followed_by_newline():
    assert strip_markdown_fences("```\nbody\n```\n") == "body"


def test_fence_empty_block_unchanged():
    assert strip_markdown_fences("```\n```") == "```\n```"
