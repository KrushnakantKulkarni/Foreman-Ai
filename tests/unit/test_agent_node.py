from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.checkpoint.memory import InMemorySaver

from app.agents.graph import compile_agent_graph
from app.agents.nodes import agent_node
from app.llm.gateway import LLMGateway
from app.llm.models import LLMResponse, ToolCall, Usage


def make_response(content="Final answer", tool_calls=None):
    return LLMResponse(
        content=content,
        model="mock-model",
        usage=Usage(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
        ),
        tool_calls=tool_calls or [],
    )


@pytest.fixture
def gateway():
    mock = AsyncMock(spec=LLMGateway)
    mock.chat.return_value = make_response()
    return mock


# FR-044, FR-045, FR-046

@pytest.mark.asyncio
async def test_agent_node_final_answer(gateway):
    state = {
        "messages": [
            SystemMessage(content="Be helpful"),
            HumanMessage(content="Hello"),
            AIMessage(content="Hi"),
            HumanMessage(content="Explain Python"),
        ]
    }

    result = await agent_node(state, gateway, "mock-model")

    gateway.chat.assert_awaited_once()

    request = gateway.chat.await_args.args[0]

    assert request.model == "mock-model"
    assert [m.role for m in request.messages] == [
        "system", "user", "assistant", "user"
    ]
    assert [m.content for m in request.messages] == [
        "Be helpful", "Hello", "Hi", "Explain Python"
    ]

    answer = result["messages"][0]

    assert isinstance(answer, AIMessage)
    assert answer.content == "Final answer"
    assert answer.tool_calls == []


# FR-047, FR-049

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name",
    ["search_knowledge_base", "send_email", "unknown_tool"],
)
async def test_agent_node_preserves_tool_proposal(
    gateway, tool_name
):
    gateway.chat.return_value = make_response(
        content="",
        tool_calls=[
            ToolCall(
                id="call-1",
                name=tool_name,
                arguments={"query": "Python"},
            )
        ],
    )

    result = await agent_node(
        {"messages": [HumanMessage(content="Use a tool")]},
        gateway,
        "mock-model",
    )

    gateway.chat.assert_awaited_once()

    assert result["messages"][0].tool_calls == [
        {
            "id": "call-1",
            "name": tool_name,
            "args": {"query": "Python"},
            "type": "tool_call",
        }
    ]


# FR-048

@pytest.mark.asyncio
async def test_empty_state_does_not_call_gateway(gateway):
    result = await agent_node({}, gateway, "mock-model")

    assert result == {"messages": []}
    gateway.chat.assert_not_awaited()


@pytest.mark.asyncio
async def test_compiled_graph_with_mocked_gateway(gateway):
    graph = compile_agent_graph(
        InMemorySaver(),
        gateway=gateway,
        model="mock-model",
    )

    result = await graph.ainvoke(
        {"messages": [HumanMessage(content="Hello")]},
        {"configurable": {"thread_id": str(uuid4())}},
    )

    assert len(result["messages"]) == 2
    assert result["messages"][0].content == "Hello"
    assert result["messages"][1].content == "Final answer"

    gateway.chat.assert_awaited_once()


def test_legacy_response_without_tool_calls():
    response = LLMResponse(
        content="Hello",
        model="mock-model",
        usage=Usage(
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
        ),
    )

    assert response.tool_calls == []


# FR-049

@pytest.mark.asyncio
async def test_missing_gateway_is_rejected():
    with pytest.raises(ValueError, match="configured"):
        await agent_node(
            {"messages": [HumanMessage(content="Hello")]},
            None,
            "mock-model",
        )


@pytest.mark.asyncio
async def test_unsupported_tool_message_is_rejected(gateway):
    with pytest.raises(ValueError, match="Unsupported"):
        await agent_node(
            {
                "messages": [
                    ToolMessage(
                        content="Result",
                        tool_call_id="call-1",
                    )
                ]
            },
            gateway,
            "mock-model",
        )

    gateway.chat.assert_not_awaited()


@pytest.mark.asyncio
async def test_unsupported_tool_history_is_rejected(gateway):
    message = AIMessage(
        content="",
        tool_calls=[
            {
                "id": "call-1",
                "name": "send_email",
                "args": {},
            }
        ],
    )

    with pytest.raises(ValueError, match="Tool-call history"):
        await agent_node(
            {"messages": [message]},
            gateway,
            "mock-model",
        )

    gateway.chat.assert_not_awaited()


@pytest.mark.asyncio
async def test_gateway_failure_propagates(gateway):
    gateway.chat.side_effect = RuntimeError("Gateway failed")

    with pytest.raises(RuntimeError, match="Gateway failed"):
        await agent_node(
            {"messages": [HumanMessage(content="Hello")]},
            gateway,
            "mock-model",
        )
