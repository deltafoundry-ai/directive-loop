import typing

import pytest

import app.core as core
from app.core.state import GraphState, _GraphStateRequired


def test_graph_state_field_annotations():
    hints = typing.get_type_hints(GraphState)
    assert {"agent_name", "metadata"} <= set(hints)
    assert hints["agent_name"] is str
    assert hints["metadata"] is dict


def test_graph_state_declares_all_five_fields():
    expected = {
        "agent_name",
        "metadata",
        "project_context",
        "directive",
        "milestones_content",
    }
    assert GraphState.__required_keys__ | GraphState.__optional_keys__ == expected


def test_graph_state_required_and_optional_keys():
    assert GraphState.__required_keys__ == frozenset({"agent_name", "metadata"})
    assert GraphState.__optional_keys__ == frozenset(
        {"project_context", "directive", "milestones_content"}
    )


def test_graph_state_totality_flags():
    assert GraphState.__total__ is False
    assert _GraphStateRequired.__total__ is True
    assert _GraphStateRequired.__required_keys__ == frozenset({"agent_name", "metadata"})
    assert _GraphStateRequired.__optional_keys__ == frozenset()


def test_issubclass_on_typeddict_raises_type_error():
    with pytest.raises(TypeError):
        issubclass(GraphState, _GraphStateRequired)


def test_planning_field_annotations():
    hints = typing.get_type_hints(GraphState)
    assert hints["project_context"] == typing.Optional[str]
    assert hints["directive"] == typing.Optional[str]
    assert hints["milestones_content"] == typing.Optional[
        typing.Union[typing.List[str], str]
    ]


def test_minimal_state_without_planning_fields_is_valid_shape():
    state: GraphState = {"agent_name": "a", "metadata": {}}
    assert state["agent_name"] == "a"
    assert state.get("project_context") is None


def test_core_exports_include_graph_state_and_prior_exports():
    prior = {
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
    assert prior <= set(core.__all__)
    assert core.GraphState is GraphState
