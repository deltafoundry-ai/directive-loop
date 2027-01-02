import typing
from typing import List, Optional, Union

import pytest

from app.core import GraphState as ExportedGraphState
from app.core.state import GraphState, _GraphStateRequired

REQUIRED_KEYS = frozenset({"agent_name", "metadata"})
PLANNING_KEYS = frozenset({"project_context", "directive", "milestones_content"})


def test_graph_state_field_annotations():
    hints = typing.get_type_hints(GraphState)

    assert hints["agent_name"] is str
    assert hints["metadata"] is dict


def test_graph_state_declares_all_five_fields():
    assert REQUIRED_KEYS | PLANNING_KEYS <= set(typing.get_type_hints(GraphState))


def test_graph_state_planning_field_annotations():
    hints = typing.get_type_hints(GraphState)

    assert hints["project_context"] == Optional[str]
    assert hints["directive"] == Optional[str]
    assert hints["milestones_content"] == Optional[Union[List[str], str]]


def test_graph_state_required_optional_partition():
    assert GraphState.__total__ is False
    assert GraphState.__required_keys__ == REQUIRED_KEYS
    assert GraphState.__optional_keys__ == PLANNING_KEYS


def test_graph_state_required_base():
    assert _GraphStateRequired.__total__ is True
    assert _GraphStateRequired.__required_keys__ == REQUIRED_KEYS
    assert _GraphStateRequired.__optional_keys__ == frozenset()


def test_graph_state_rejects_issubclass():
    # TypedDicts refuse class checks; inspect the key attributes instead.
    with pytest.raises(TypeError):
        issubclass(GraphState, _GraphStateRequired)


def test_graph_state_package_export_is_same_object():
    assert ExportedGraphState is GraphState
