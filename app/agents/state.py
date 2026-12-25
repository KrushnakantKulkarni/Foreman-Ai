from typing import Annotated, NotRequired, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages


MAX_ITERATIONS = 10


class IterationLimitError(Exception):
    """Raised when the agent iteration budget is exhausted."""


class AgentState(TypedDict):
    """Shared state for agent execution."""

    messages: Annotated[list[AnyMessage], add_messages]
    instructions: NotRequired[str]
    iteration_count: NotRequired[int]
    approval_decision: NotRequired[bool]
    run_id: NotRequired[str]
    allowed_tools: NotRequired[tuple[str, ...]]
    rag_used: NotRequired[bool]
    rag_sources: NotRequired[list[dict]]
