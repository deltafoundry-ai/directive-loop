"""Graph state shared between workflow nodes."""
from typing import List, Optional, TypedDict, Union


class _GraphStateRequired(TypedDict):
    """Fields that every graph state carries."""

    agent_name: str
    metadata: dict


class GraphState(_GraphStateRequired, total=False):
    """State passed through the workflow graph."""

    project_context: Optional[str]  # Absolute path to data/{project_name}
    directive: Optional[str]  # Strategic directive content (full text)
    # Written milestone file paths. Producers populate only the List[str]
    # form; the str arm is legacy tolerance.
    milestones_content: Optional[Union[List[str], str]]
