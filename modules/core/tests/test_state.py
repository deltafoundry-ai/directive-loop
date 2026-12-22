"""Tests for the graph state definition."""
import typing
from typing import List, Optional, Union

import pytest

from app.core.state import GraphState, _GraphStateRequired

BASE_FIELDS = frozenset({"agent_name", "metadata"})
PLANNING_FIELDS = frozenset({"project_context", "directive", "milestones_content"})


def test_graph_state_field_annotations():
    hints = typing.get_type_hints(GraphState)

    assert hints["agent_name"] is str
    assert hints["metadata"] is dict


def test_graph_state_base_fields_are_required():
    assert "agent_name" in GraphState.__required_keys__
    assert "metadata" in GraphState.__required_keys__


def test_graph_state_declares_all_five_fields():
    assert set(typing.get_type_hints(GraphState)) == {
        "agent_name",
        "metadata",
        "project_context",
        "directive",
        "milestones_content",
    }


def test_required_base_is_total():
    assert _GraphStateRequired.__total__ is True
    assert _GraphStateRequired.__required_keys__ == BASE_FIELDS
    assert _GraphStateRequired.__optional_keys__ == frozenset()


def test_graph_state_splits_required_and_optional_keys():
    assert GraphState.__total__ is False
    assert GraphState.__required_keys__ == BASE_FIELDS
    assert GraphState.__optional_keys__ == PLANNING_FIELDS


def test_graph_state_does_not_support_issubclass():
    with pytest.raises(TypeError):
        issubclass(GraphState, _GraphStateRequired)


def test_graph_state_planning_field_annotations():
    hints = typing.get_type_hints(GraphState)

    assert hints["project_context"] == Optional[str]
    assert hints["directive"] == Optional[str]
    assert hints["milestones_content"] == Optional[Union[List[str], str]]


def test_graph_state_is_exported_without_its_base():
    import app.core

    assert app.core.GraphState is GraphState
    assert "GraphState" in app.core.__all__
    assert "_GraphStateRequired" not in app.core.__all__
