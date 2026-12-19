from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
)

from app.agents.state import AgentState
from app.llm.gateway import LLMGateway
from app.llm.models import LLMRequest, Message


async def agent_node(
    state: AgentState,
    gateway: LLMGateway | None,
    model: str | None,
) -> dict:
    """Call the LLM and return its answer or tool proposals."""

    history = state.get("messages", [])

    if not history:
        return {"messages": []}

    if gateway is None or not model:
        raise ValueError("Agent gateway and model must be configured")

    messages = []

    for message in history:
        if isinstance(message, HumanMessage):
            role = "user"
        elif isinstance(message, SystemMessage):
            role = "system"
        elif isinstance(message, AIMessage):
            if message.tool_calls or message.invalid_tool_calls:
                raise ValueError("Tool-call history is not supported yet")
            role = "assistant"
        else:
            raise ValueError("Unsupported message type")

        if not isinstance(message.content, str):
            raise ValueError("Only text message content is supported")

        messages.append(
            Message(role=role, content=message.content)
        )

    request = LLMRequest(
        messages=messages,
        model=model,
    )

    response = await gateway.chat(request)

    answer = AIMessage(
        content=response.content,
        tool_calls=[
            {
                "id": call.id,
                "name": call.name,
                "args": call.arguments,
                "type": "tool_call",
            }
            for call in response.tool_calls
        ],
    )

    return {"messages": [answer]}
