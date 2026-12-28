"""Core graph state definition."""
from typing import List, Optional, TypedDict, Union


class _GraphStateRequired(TypedDict):
    agent_name: str
    metadata: dict


class GraphState(_GraphStateRequired, total=False):
    # Absolute path to data/{project_name}.
    project_context: Optional[str]
    # Full strategic directive text.
    directive: Optional[str]
    # List of written milestone file paths (canonical); str kept for legacy tolerance.
    milestones_content: Optional[Union[List[str], str]]
