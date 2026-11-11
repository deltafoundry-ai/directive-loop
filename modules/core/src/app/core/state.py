"""Typed state shared across the core graph."""
from typing import List, Optional, TypedDict, Union


class _GraphStateRequired(TypedDict):
    """Pre-existing keys; these stay required."""

    agent_name: str
    metadata: dict


class GraphState(_GraphStateRequired, total=False):
    """Graph state: required base keys plus optional planning fields."""

    project_context: Optional[str]
    directive: Optional[str]
    milestones_content: Optional[Union[List[str], str]]
