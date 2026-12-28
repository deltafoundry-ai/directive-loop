"""Graph state shared across the framework."""

from typing import List, Optional, TypedDict, Union


class _GraphStateRequired(TypedDict):
    """Keys every graph state carries."""

    agent_name: str
    metadata: dict


class GraphState(_GraphStateRequired, total=False):
    """State carried through an agent graph.

    The keys declared here are the planning-phase context and may be absent.
    """

    # Absolute path to data/{project_name}.
    project_context: Optional[str]
    # Full text of the strategic directive.
    directive: Optional[str]
    # Paths of the written milestone files; producers populate the list form.
    milestones_content: Optional[Union[List[str], str]]
