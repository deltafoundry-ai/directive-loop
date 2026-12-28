import typing

import pytest

import app.core
from app.core.state import GraphState, _GraphStateRequired

FIVE_FIELDS = {
    "agent_name",
    "metadata",
    "project_context",
    "directive",
    "milestones_content",
}


def test_graph_state_field_annotations():
    hints = typing.get_type_hints(GraphState)
    assert {"agent_name", "metadata"} <= set(hints)
    assert hints["metadata"] is dict
    assert hints["agent_name"] is str


def test_graph_state_required_keys():
    assert {"agent_name", "metadata"} <= GraphState.__required_keys__


def test_graph_state_declares_all_five_fields():
    hints = typing.get_type_hints(GraphState)
    assert FIVE_FIELDS <= set(hints)
    assert hints["agent_name"] is str
    assert hints["metadata"] is dict
    assert hints["project_context"] == typing.Optional[str]
    assert hints["directive"] == typing.Optional[str]
    assert hints["milestones_content"] == typing.Optional[
        typing.Union[typing.List[str], str]
    ]


def test_graph_state_typeddict_properties():
    assert GraphState.__total__ is False
    assert GraphState.__required_keys__ == frozenset({"agent_name", "metadata"})
    assert GraphState.__optional_keys__ == frozenset(
        {"project_context", "directive", "milestones_content"}
    )
    assert _GraphStateRequired.__total__ is True
    assert _GraphStateRequired.__required_keys__ == frozenset(
        {"agent_name", "metadata"}
    )


def test_graph_state_issubclass_raises_type_error():
    with pytest.raises(TypeError):
        issubclass(GraphState, _GraphStateRequired)


def test_graph_state_optional_fields_may_be_omitted_or_set():
    minimal: GraphState = {"agent_name": "a", "metadata": {}}
    assert minimal["agent_name"] == "a"
    full: GraphState = {
        "agent_name": "a",
        "metadata": {},
        "project_context": "/abs/data/p",
        "directive": "text",
        "milestones_content": ["/abs/m1.md"],
    }
    assert set(full) == FIVE_FIELDS


def test_graph_state_exported_from_package():
    assert app.core.GraphState is GraphState
    assert "GraphState" in app.core.__all__
    assert FIVE_FIELDS <= set(typing.get_type_hints(app.core.GraphState))
