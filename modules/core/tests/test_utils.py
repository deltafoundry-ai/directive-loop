"""Tests for ``app.core.utils``: path resolution and Markdown fence stripping."""
import os
from pathlib import Path

import pytest

from app.core.utils import resolve_blueprints_dir, resolve_project_root, strip_markdown_fences


# --- resolve_project_root ----------------------------------------------------------------


def test_resolve_project_root_honors_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DELTA_PROJECT_ROOT", str(tmp_path / "proj"))
    assert resolve_project_root() == tmp_path / "proj"


def test_resolve_project_root_unset_falls_back_to_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("DELTA_PROJECT_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    assert resolve_project_root() == Path(os.getcwd())
    assert resolve_project_root() == tmp_path.resolve()


def test_resolve_project_root_empty_string_falls_back_to_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "")
    monkeypatch.chdir(tmp_path)
    assert resolve_project_root() == Path(os.getcwd())
    assert resolve_project_root() == tmp_path.resolve()


# --- resolve_blueprints_dir --------------------------------------------------------------


def test_resolve_blueprints_dir_honors_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "/elsewhere/bp")
    assert resolve_blueprints_dir() == Path("/elsewhere/bp")


def test_resolve_blueprints_dir_unset_falls_back_to_project_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
    assert resolve_blueprints_dir() == Path("/root/blueprints")


def test_resolve_blueprints_dir_empty_string_falls_back_to_project_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "")
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/root")
    assert resolve_blueprints_dir() == resolve_project_root() / "blueprints"
    assert resolve_blueprints_dir() == Path("/root/blueprints")


def test_resolution_reads_env_on_every_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR", raising=False)
    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/first")
    assert resolve_project_root() == Path("/first")
    assert resolve_blueprints_dir() == Path("/first/blueprints")

    monkeypatch.setenv("DELTA_PROJECT_ROOT", "/second")
    assert resolve_project_root() == Path("/second")
    assert resolve_blueprints_dir() == Path("/second/blueprints")

    monkeypatch.setenv("DELTA_BLUEPRINTS_DIR", "/third/bp")
    assert resolve_blueprints_dir() == Path("/third/bp")
    monkeypatch.delenv("DELTA_BLUEPRINTS_DIR")
    assert resolve_blueprints_dir() == Path("/second/blueprints")


# --- strip_markdown_fences ---------------------------------------------------------------


def test_no_fence_pass_through() -> None:
    text = "# Title\n\nSome body text."
    assert strip_markdown_fences(text) == text


def test_markdown_fence_stripped() -> None:
    assert strip_markdown_fences("```markdown\n# Title\nbody\n```") == "# Title\nbody"


def test_plain_fence_stripped() -> None:
    assert strip_markdown_fences("```\n# Title\nbody\n```") == "# Title\nbody"


def test_whitespace_inside_fences_is_stripped_from_body() -> None:
    assert strip_markdown_fences("```markdown\n  # Title\nbody\n\n```") == "# Title\nbody"


def test_unfenced_input_with_trailing_newline_is_byte_identical() -> None:
    text = "# Title\nbody\n"
    assert strip_markdown_fences(text) == text


def test_interior_fences_preserved() -> None:
    text = "```markdown\n# Doc\n\n```python\nprint(1)\n```\n\nAfter.\n```"
    assert strip_markdown_fences(text) == "# Doc\n\n```python\nprint(1)\n```\n\nAfter."


def test_interior_fence_only_input_unchanged() -> None:
    text = "Intro\n```python\nprint(1)\n```\nOutro"
    assert strip_markdown_fences(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "```markdown\n# Title\nbody",  # opening fence only
        "```\n# Title\nbody",  # plain opening fence only
        "# Title\nbody\n```",  # closing fence only
    ],
)
def test_mismatched_fences_unchanged(text: str) -> None:
    assert strip_markdown_fences(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "```python\nprint(1)\n```",
        "```markdown hello\nworld\n```",
    ],
)
def test_other_opening_fence_unchanged(text: str) -> None:
    assert strip_markdown_fences(text) == text


def test_closing_fence_followed_by_newline() -> None:
    assert strip_markdown_fences("```\nbody\n```\n") == "body"


def test_empty_fenced_block_unchanged() -> None:
    assert strip_markdown_fences("```\n```") == "```\n```"


def test_inline_fence_markers_unchanged() -> None:
    assert strip_markdown_fences("```markdown hello```") == "```markdown hello```"
