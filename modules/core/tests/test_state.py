import typing

import pytest

from app.core.state import GraphState, _GraphStateRequired


def test_graph_state_field_annotations():
    hints = typing.get_type_hints(GraphState)
    assert hints["agent_name"] is str
    assert hints["metadata"] is dict


def test_graph_state_required_keys_include_both_fields():
    assert {"agent_name", "metadata"} <= GraphState.__required_keys__


def test_graph_state_is_constructible():
    state: GraphState = {"agent_name": "a", "metadata": {}}
    assert state["agent_name"] == "a"


def test_graph_state_declares_all_five_fields():
    hints = typing.get_type_hints(GraphState)
    assert {
        "agent_name",
        "metadata",
        "project_context",
        "directive",
        "milestones_content",
    } <= set(hints)
    assert {
        "agent_name",
        "metadata",
        "project_context",
        "directive",
        "milestones_content",
    } <= set(GraphState.__annotations__) | set(_GraphStateRequired.__annotations__)


def test_graph_state_field_annotations_widened_key_set():
    hints = typing.get_type_hints(GraphState)
    assert {"agent_name", "metadata"} <= set(hints)
    assert hints["agent_name"] is str
    assert hints["metadata"] is dict
    assert hints["project_context"] == typing.Optional[str]
    assert hints["directive"] == typing.Optional[str]
    assert hints["milestones_content"] == typing.Optional[
        typing.Union[typing.List[str], str]
    ]


def test_graph_state_typeddict_partition():
    assert GraphState.__total__ is False
    assert _GraphStateRequired.__total__ is True
    assert GraphState.__required_keys__ == frozenset({"agent_name", "metadata"})
    assert GraphState.__optional_keys__ == frozenset(
        {"project_context", "directive", "milestones_content"}
    )
    assert _GraphStateRequired.__required_keys__ == frozenset(
        {"agent_name", "metadata"}
    )
    assert _GraphStateRequired.__optional_keys__ == frozenset()


def test_graph_state_planning_fields_optional_in_construction():
    state: GraphState = {"agent_name": "a", "metadata": {}}
    assert "project_context" not in state
    full: GraphState = {
        "agent_name": "a",
        "metadata": {},
        "project_context": "/data/p",
        "directive": "text",
        "milestones_content": ["m1.md"],
    }
    assert full["milestones_content"] == ["m1.md"]


def test_issubclass_on_typeddict_raises_type_error():
    with pytest.raises(TypeError):
        issubclass(GraphState, _GraphStateRequired)


def test_graph_state_exported_from_package():
    import app.core

    assert "GraphState" in app.core.__all__
    assert app.core.GraphState is GraphState
