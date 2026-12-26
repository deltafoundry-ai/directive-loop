"""Workflow execution state schema."""
from typing import List, Optional, TypedDict, Union


class _GraphStateRequired(TypedDict):
    """Required SD-01 base fields shared across execution nodes."""

    agent_name: str
    metadata: dict


class GraphState(_GraphStateRequired, total=False):
    """Shared state passed across execution nodes.

    Inherits the required base fields; the planning-phase fields are optional.
    """

    project_context: Optional[str]
    directive: Optional[str]
    milestones_content: Optional[Union[List[str], str]]
