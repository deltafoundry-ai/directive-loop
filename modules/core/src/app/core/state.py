"""Graph state structures shared across agents."""
from typing import List, Optional, TypedDict, Union


class _GraphStateRequired(TypedDict):
    """Foundational fields every graph state carries (always required)."""

    agent_name: str
    metadata: dict


class GraphState(_GraphStateRequired, total=False):
    """State passed between graph nodes.

    The base fields (``agent_name``, ``metadata``) stay required; the
    planning-phase fields below are optional.
    """

    project_context: Optional[str]
    directive: Optional[str]
    milestones_content: Optional[Union[List[str], str]]
