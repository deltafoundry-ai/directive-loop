import typing
from typing import List, Optional, Union

import pytest

from app.core.state import GraphState, _GraphStateRequired

REQUIRED_KEYS = frozenset({"agent_name", "metadata"})
OPTIONAL_KEYS = frozenset({"project_context", "directive", "milestones_content"})


def test_graph_state_field_annotations():
    hints = typing.get_type_hints(GraphState)

    assert hints["agent_name"] is str
    assert hints["metadata"] is dict


def test_graph_state_declares_all_five_fields():
    hints = typing.get_type_hints(GraphState)

    assert hints["agent_name"] is str
    assert hints["metadata"] is dict
    assert hints["project_context"] == Optional[str]
    assert hints["directive"] == Optional[str]
    assert hints["milestones_content"] == Optional[Union[List[str], str]]


def test_graph_state_splits_required_and_optional_keys():
    assert GraphState.__required_keys__ == REQUIRED_KEYS
    assert GraphState.__optional_keys__ == OPTIONAL_KEYS
    assert GraphState.__total__ is False


def test_graph_state_required_base_is_total():
    assert _GraphStateRequired.__total__ is True
    assert _GraphStateRequired.__required_keys__ == REQUIRED_KEYS


def test_graph_state_rejects_issubclass():
    # TypedDict classes refuse class checks, so structure is read from the key sets.
    with pytest.raises(TypeError):
        issubclass(GraphState, _GraphStateRequired)
