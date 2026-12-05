import typing

import pytest

import app.core as core_pkg
from app.core.state import GraphState, _GraphStateRequired


def test_graph_state_field_annotations():
    hints = typing.get_type_hints(GraphState)
    assert hints["agent_name"] is str
    assert hints["metadata"] is dict


def test_graph_state_required_keys():
    assert GraphState.__required_keys__ >= {"agent_name", "metadata"}


def test_graph_state_declares_all_five_fields():
    hints = typing.get_type_hints(GraphState)
    assert set(hints) >= {
        "agent_name",
        "metadata",
        "project_context",
        "directive",
        "milestones_content",
    }


def test_planning_field_types():
    hints = typing.get_type_hints(GraphState)
    assert hints["project_context"] == typing.Optional[str]
    assert hints["directive"] == typing.Optional[str]
    assert hints["milestones_content"] == typing.Optional[
        typing.Union[typing.List[str], str]
    ]


def test_required_base_is_total():
    assert _GraphStateRequired.__total__ is True
    assert _GraphStateRequired.__required_keys__ == frozenset(
        {"agent_name", "metadata"}
    )


def test_graph_state_partition():
    assert GraphState.__total__ is False
    assert GraphState.__required_keys__ == frozenset({"agent_name", "metadata"})
    assert GraphState.__optional_keys__ == frozenset(
        {"project_context", "directive", "milestones_content"}
    )


def test_issubclass_on_typeddict_raises_type_error():
    with pytest.raises(TypeError):
        issubclass(GraphState, _GraphStateRequired)


def test_minimal_state_constructs_without_planning_fields():
    state: GraphState = {"agent_name": "a", "metadata": {}}
    assert state["agent_name"] == "a"
    assert state["metadata"] == {}


def test_core_exports_no_prior_key_removed():
    prior = [
        "Thread",
        "ThreadRepository",
        "GraphState",
        "create_llm_client",
        "load_workflow_config",
        "get_default_claude_model",
        "get_default_gemini_model",
        "get_foreman_timeout",
        "strip_markdown_fences",
    ]
    assert set(prior) <= set(core_pkg.__all__)
    for name in prior:
        assert hasattr(core_pkg, name)
