import ast
import typing
from pathlib import Path

import pytest

from app.core import state
from app.core.state import GraphState, _GraphStateRequired


def test_graph_state_field_annotations():
    hints = typing.get_type_hints(GraphState)
    assert hints["agent_name"] is str
    assert hints["metadata"] is dict


def test_graph_state_field_annotations_include_base_fields():
    hints = typing.get_type_hints(GraphState)
    assert {"agent_name", "metadata"} <= set(hints)


def test_graph_state_required_keys_include_both_fields():
    assert {"agent_name", "metadata"} <= GraphState.__required_keys__


def test_graph_state_declares_all_five_fields():
    expected = {
        "agent_name",
        "metadata",
        "project_context",
        "directive",
        "milestones_content",
    }
    assert set(GraphState.__annotations__.keys()) == expected
    assert set(typing.get_type_hints(GraphState).keys()) == expected


def test_graph_state_planning_field_types():
    hints = typing.get_type_hints(GraphState)
    assert hints["project_context"] == typing.Optional[str]
    assert hints["directive"] == typing.Optional[str]
    assert hints["milestones_content"] == typing.Optional[typing.Union[typing.List[str], str]]


def test_graph_state_required_base_contract():
    assert _GraphStateRequired.__required_keys__ == {"agent_name", "metadata"}
    assert _GraphStateRequired.__optional_keys__ == frozenset()
    assert _GraphStateRequired.__total__ is True


def test_graph_state_subclass_contract():
    assert GraphState.__required_keys__ == {"agent_name", "metadata"}
    assert GraphState.__optional_keys__ == {
        "project_context",
        "directive",
        "milestones_content",
    }
    assert GraphState.__total__ is False


def test_issubclass_on_typed_dict_raises_type_error():
    with pytest.raises(TypeError):
        issubclass(GraphState, _GraphStateRequired)


def test_graph_state_required_fields_only():
    state_value: GraphState = {"agent_name": "lse", "metadata": {}}
    assert state_value["agent_name"] == "lse"
    assert state_value["metadata"] == {}


def test_graph_state_all_five_fields_accept_values():
    populated: GraphState = {
        "agent_name": "lse",
        "metadata": {"k": "v"},
        "project_context": "/app/data/demo",
        "directive": "full text",
        "milestones_content": ["a.md", "b.md"],
    }
    assert populated["milestones_content"] == ["a.md", "b.md"]
    legacy: GraphState = {
        "agent_name": "lse",
        "metadata": {},
        "project_context": None,
        "directive": None,
        "milestones_content": "legacy",
    }
    assert legacy["project_context"] is None
    assert legacy["milestones_content"] == "legacy"
    none_form: GraphState = {"agent_name": "lse", "metadata": {}, "milestones_content": None}
    assert none_form["milestones_content"] is None


def test_core_package_exports_graph_state_and_keeps_prior_exports():
    import app.core as core

    prior = {
        "Thread",
        "ThreadRepository",
        "create_llm_client",
        "load_workflow_config",
        "get_default_claude_model",
        "get_default_gemini_model",
        "get_foreman_timeout",
        "strip_markdown_fences",
    }
    assert "GraphState" in core.__all__
    assert prior <= set(core.__all__)
    assert core.GraphState is GraphState
    assert "_GraphStateRequired" not in core.__all__
    assert not hasattr(core, "_GraphStateRequired")


def test_state_imports_no_llm_library():
    tree = ast.parse(Path(state.__file__).read_text())
    modules = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    roots = {m.split(".")[0] for m in modules}
    banned = {"langchain", "langgraph", "langchain_core", "google", "anthropic", "openai"}
    assert not (roots & banned)
