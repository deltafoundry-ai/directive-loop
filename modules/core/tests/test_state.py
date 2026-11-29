import ast
import typing
from pathlib import Path

import pytest

import app.core as app_core
from app.core import state
from app.core.state import GraphState, _GraphStateRequired

LLM_LIBRARIES = {"google", "genai", "openai", "anthropic", "langchain", "langgraph", "litellm"}


def _imported_top_level_modules(source: str) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            modules.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module.split(".")[0])
    return modules


def test_graph_state_field_annotations() -> None:
    hints = typing.get_type_hints(GraphState)
    assert hints["agent_name"] is str
    assert hints["metadata"] is dict


def test_graph_state_fields_are_required() -> None:
    assert {"agent_name", "metadata"} <= GraphState.__required_keys__


def test_graph_state_declares_all_five_fields() -> None:
    hints = typing.get_type_hints(GraphState)
    assert {
        "agent_name",
        "metadata",
        "project_context",
        "directive",
        "milestones_content",
    } <= set(hints)
    assert hints["agent_name"] is str
    assert hints["metadata"] is dict
    assert hints["project_context"] == typing.Optional[str]
    assert hints["directive"] == typing.Optional[str]
    assert hints["milestones_content"] == typing.Optional[
        typing.Union[typing.List[str], str]
    ]


def test_graph_state_metadata_is_bare_dict_not_parameterized() -> None:
    hints = typing.get_type_hints(GraphState)
    assert hints["metadata"] is dict
    assert hints["metadata"] != dict[str, typing.Any]
    assert typing.get_args(hints["metadata"]) == ()


def test_graph_state_is_total_false() -> None:
    assert GraphState.__total__ is False


def test_graph_state_required_keys_are_base_fields() -> None:
    assert GraphState.__required_keys__ == frozenset({"agent_name", "metadata"})


def test_graph_state_optional_keys_are_planning_fields() -> None:
    assert GraphState.__optional_keys__ == frozenset(
        {"project_context", "directive", "milestones_content"}
    )


def test_graph_state_required_base_is_total() -> None:
    assert _GraphStateRequired.__total__ is True
    assert _GraphStateRequired.__required_keys__ == frozenset({"agent_name", "metadata"})
    assert _GraphStateRequired.__optional_keys__ == frozenset()


def test_issubclass_on_typed_dict_raises_type_error() -> None:
    # TypedDict classes reject issubclass(); structure is asserted through
    # __required_keys__ / __optional_keys__ / __total__ instead.
    with pytest.raises(TypeError):
        issubclass(GraphState, _GraphStateRequired)


def test_graph_state_planning_fields_are_optional_at_construction() -> None:
    minimal: GraphState = {"agent_name": "planner", "metadata": {}}
    assert minimal["agent_name"] == "planner"
    assert minimal.get("project_context") is None
    full: GraphState = {
        "agent_name": "planner",
        "metadata": {"k": "v"},
        "project_context": "/app/data/demo",
        "directive": "# Directive",
        "milestones_content": ["/app/data/demo/.ai/milestones/MILESTONE_1.md"],
    }
    assert full["milestones_content"] == ["/app/data/demo/.ai/milestones/MILESTONE_1.md"]


def test_graph_state_exported_from_app_core() -> None:
    assert "GraphState" in app_core.__all__
    assert app_core.GraphState is GraphState


def test_no_prior_core_export_removed() -> None:
    # The export surface of app.core before Milestone 9.
    pre_milestone_exports = {
        "Thread",
        "ThreadRepository",
        "GraphState",
        "create_llm_client",
        "load_workflow_config",
        "get_default_claude_model",
        "get_default_gemini_model",
        "get_foreman_timeout",
        "strip_markdown_fences",
    }
    assert pre_milestone_exports <= set(app_core.__all__)
    for name in pre_milestone_exports:
        assert hasattr(app_core, name)


def test_import_scanner_detects_llm_import() -> None:
    decoy = "from google import genai\nimport openai\nfrom typing import TypedDict\n"
    assert _imported_top_level_modules(decoy) & LLM_LIBRARIES == {"google", "openai"}


def test_state_imports_nothing_from_an_llm_library() -> None:
    source = Path(state.__file__).read_text()
    imported = _imported_top_level_modules(source)
    assert "typing" in imported
    assert not imported & LLM_LIBRARIES
