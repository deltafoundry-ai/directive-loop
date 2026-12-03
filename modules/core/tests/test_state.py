import typing
from typing import List, Optional, Union

import pytest

from app.core import GraphState as ExportedGraphState
from app.core.state import GraphState, _GraphStateRequired


def test_graph_state_field_annotations():
    hints = typing.get_type_hints(GraphState)
    assert {"agent_name", "metadata"} <= set(hints)
    assert hints["agent_name"] is str
    assert hints["metadata"] is dict


def test_graph_state_declares_all_five_fields():
    hints = typing.get_type_hints(GraphState)
    assert set(hints) == {
        "agent_name",
        "metadata",
        "project_context",
        "directive",
        "milestones_content",
    }
    assert hints["project_context"] == Optional[str]
    assert hints["directive"] == Optional[str]
    assert hints["milestones_content"] == Optional[Union[List[str], str]]


def test_graph_state_required_and_optional_keys():
    assert GraphState.__required_keys__ == frozenset({"agent_name", "metadata"})
    assert GraphState.__optional_keys__ == frozenset(
        {"project_context", "directive", "milestones_content"}
    )
    assert GraphState.__total__ is False


def test_required_base_is_total():
    assert _GraphStateRequired.__total__ is True
    assert _GraphStateRequired.__required_keys__ == frozenset({"agent_name", "metadata"})
    assert _GraphStateRequired.__optional_keys__ == frozenset()
    hints = typing.get_type_hints(_GraphStateRequired)
    assert hints["agent_name"] is str
    assert hints["metadata"] is dict


def test_issubclass_on_typeddict_raises_type_error():
    # Documents TypedDict behaviour: structural checks use __required_keys__, not issubclass.
    with pytest.raises(TypeError):
        issubclass(GraphState, _GraphStateRequired)


def test_instantiate_with_required_keys_only():
    state: GraphState = {"agent_name": "a", "metadata": {}}
    assert state["agent_name"] == "a"
    assert "directive" not in state


def test_instantiate_with_all_five_fields():
    state: GraphState = {
        "agent_name": "a",
        "metadata": {"k": 1},
        "project_context": "/data/proj",
        "directive": "full text",
        "milestones_content": ["m1.md", "m2.md"],
    }
    assert state["milestones_content"] == ["m1.md", "m2.md"]
    assert state["project_context"] == "/data/proj"


def test_graph_state_exported_from_package():
    assert ExportedGraphState is GraphState
