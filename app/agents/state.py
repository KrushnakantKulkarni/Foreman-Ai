from typing import Annotated, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages


class AgentState(TypedDict):
    """Shared state for agent execution."""

    messages: Annotated[list[AnyMessage], add_messages]
