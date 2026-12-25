import json

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)

from app.agents.state import (
    AgentState,
    IterationLimitError,
    MAX_ITERATIONS,
)
from langgraph.types import interrupt

from app.core.observability import observe, update_observation
from app.llm.gateway import LLMGateway
from app.llm.models import LLMRequest, Message
from app.tools.registry import ToolExecutionError, ToolExecutor


async def agent_node(
    state: AgentState,
    gateway: LLMGateway | None,
    model: str | None,
) -> dict:
    """Call the LLM and return its answer or tool proposals."""

    iteration_count = state.get("iteration_count", 0)

    if type(iteration_count) is not int or iteration_count < 0:
        raise IterationLimitError("Invalid iteration count")

    if iteration_count >= MAX_ITERATIONS:
        raise IterationLimitError("Agent iteration limit reached")

    history = state.get("messages", [])

    if not history:
        return {"messages": []}

    if gateway is None or not model:
        raise ValueError("Agent gateway and model must be configured")

    messages = []
    if "instructions" in state:
        messages.append(Message(role="system", content=state["instructions"]))

    for message in history:
        if isinstance(message, HumanMessage):
            role = "user"
        elif isinstance(message, SystemMessage):
            if "instructions" in state:
                continue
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

    with observe("llm.chat", as_type="generation", model=model) as generation:
        response = await gateway.chat(request)

        update_observation(
            generation,
            model=response.model,
            usage_details={
                "input": response.usage.prompt_tokens,
                "output": response.usage.completion_tokens,
                "total": response.usage.total_tokens,
            },
        )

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

    return {
        "messages": [answer],
        "iteration_count": iteration_count + 1,
    }



async def tool_node(
    state: AgentState,
    executor: ToolExecutor | None,
) -> dict:
    """Execute permitted tool proposals and return correlated results."""

    if executor is None:
        raise ToolExecutionError("Tool executor is not configured")

    messages = state.get("messages", [])

    if not messages or not isinstance(messages[-1], AIMessage):
        raise ToolExecutionError("Expected assistant message")

    last_message = messages[-1]

    if last_message.invalid_tool_calls:
        raise ToolExecutionError("Invalid tool calls")

    seen_ids = set()

    for call in last_message.tool_calls:
        call_id = call.get("id")

        if not isinstance(call_id, str) or not call_id.strip():
            raise ToolExecutionError("Missing tool call ID")

        if call_id in seen_ids:
            raise ToolExecutionError("Duplicate tool call ID")

        seen_ids.add(call_id)

    results = []

    for call in last_message.tool_calls:
        name = call["name"]
        arguments = call["args"]

        try:
            if not isinstance(name, str) or not name.strip():
                raise ToolExecutionError("Invalid tool name")

            if not isinstance(arguments, dict):
                raise ToolExecutionError("Invalid tool arguments")

            result = await executor.execute(name, arguments)

            payload = {
                "status": "success",
                "result": result,
            }
            status = "success"

        except ToolExecutionError as exc:
            payload = {
                "status": "refused",
                "code": "tool_execution_refused",
                "reason": str(exc),
            }
            status = "error"

        results.append(
            ToolMessage(
                content=json.dumps(payload),
                tool_call_id=call["id"],
                name=name,
                status=status,
            )
        )

    return {"messages": results}



async def human_approval_node(state: AgentState) -> dict:
    """Pause sensitive proposals until a trusted decision is supplied."""

    from app.agents.routing import route_agent

    if route_agent(state) != "approval":
        raise ToolExecutionError("Expected sensitive tool proposal")

    last_message = state["messages"][-1]

    decision = interrupt(
        {
            "type": "human_approval_required",
            "tool_calls": [
                {
                    "id": call["id"],
                    "name": call["name"],
                    "arguments": call["args"],
                }
                for call in last_message.tool_calls
            ],
        }
    )

    if type(decision) is not bool:
        raise ToolExecutionError("Invalid approval decision")

    return {"approval_decision": decision}
