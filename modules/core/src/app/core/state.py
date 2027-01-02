"""Graph state shared across the core module."""

from typing import List, Optional, TypedDict, Union


class _GraphStateRequired(TypedDict):
    """Keys every state carries; consumers read them without ``.get()``."""

    agent_name: str
    metadata: dict


class GraphState(_GraphStateRequired, total=False):
    """State carried between steps of a workflow, with optional planning fields."""

    # Absolute path to data/{project_name}.
    project_context: Optional[str]
    # Strategic directive content (full text).
    directive: Optional[str]
    # Written milestone file paths. Producers give only List[str]; the str arm
    # is legacy tolerance that consumers must not branch on.
    milestones_content: Optional[Union[List[str], str]]
