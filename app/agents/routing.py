from typing import Literal

from langchain_core.messages import AIMessage
from langgraph.graph import END

from app.agents.state import AgentState
from app.tools.registry import ToolExecutionError, get_tool


def route_agent(
    state: AgentState,
) -> Literal["__end__", "tool", "approval"]:
    """Choose the next destination without executing tools."""

    messages = state.get("messages", [])

    if not messages:
        return END

    last_message = messages[-1]

    if not isinstance(last_message, AIMessage):
        raise ToolExecutionError("Expected assistant message")

    if last_message.invalid_tool_calls:
        raise ToolExecutionError("Invalid tool calls")

    if not last_message.tool_calls:
        return END

    requires_approval = False
    seen_ids = set()

    for call in last_message.tool_calls:
        call_id = call.get("id")

        if not isinstance(call_id, str) or not call_id.strip():
            raise ToolExecutionError("Missing tool call ID")

        if call_id in seen_ids:
            raise ToolExecutionError("Duplicate tool call ID")

        seen_ids.add(call_id)

        name = call.get("name")
        arguments = call.get("args")

        if not isinstance(name, str) or not name.strip():
            raise ToolExecutionError("Invalid tool name")

        if not isinstance(arguments, dict):
            raise ToolExecutionError("Invalid tool arguments")

        tool = get_tool(name)

        if tool.sensitive:
            requires_approval = True

    if requires_approval:
        return "approval"

    return "tool"
