"""Graph state schema shared by the core agents."""
from typing import List, Optional, TypedDict, Union


class _GraphStateRequired(TypedDict):
    agent_name: str
    metadata: dict


class GraphState(_GraphStateRequired, total=False):
    project_context: Optional[str]
    directive: Optional[str]
    milestones_content: Optional[Union[List[str], str]]
