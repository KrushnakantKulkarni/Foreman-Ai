import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver

from app.agents.graph import compile_agent_graph
from app.agents.nodes import tool_node
from app.llm.gateway import LLMGateway
from app.llm.models import LLMResponse, ToolCall, Usage
from app.tools.registry import ToolExecutionError, ToolExecutor


def make_call(name, arguments=None, call_id="call-1"):
    return {
        "name": name,
        "args": arguments if arguments is not None else {},
        "id": call_id,
        "type": "tool_call",
    }


def make_state(*calls):
    return {
        "messages": [
            AIMessage(content="", tool_calls=list(calls))
        ]
    }


# FR-057, FR-058, FR-062
@pytest.mark.asyncio
async def test_non_sensitive_tool_executes():
    search = AsyncMock(return_value=["Python document"])

    executor = ToolExecutor(
        ["search_knowledge_base"],
        knowledge_search=search,
    )

    state = make_state(
        make_call(
            "search_knowledge_base",
            {"query": "Python"},
        )
    )

    result = await tool_node(state, executor)
    message = result["messages"][0]

    assert isinstance(message, ToolMessage)
    assert message.name == "search_knowledge_base"
    assert message.tool_call_id == "call-1"
    assert message.status == "success"

    assert json.loads(message.content) == {
        "status": "success",
        "result": ["Python document"],
    }

    search.assert_awaited_once_with("Python")


# FR-059
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    ["send_email", "code_interpreter"],
)
async def test_sensitive_tool_never_auto_executes(name):
    executor = ToolExecutor([name])

    result = await tool_node(
        make_state(make_call(name)),
        executor,
    )

    message = result["messages"][0]

    assert message.status == "error"
    assert message.tool_call_id == "call-1"

    assert json.loads(message.content) == {
        "status": "refused",
        "code": "tool_execution_refused",
        "reason": "Tool requires approval",
    }


# FR-060
@pytest.mark.asyncio
async def test_unknown_tool_returns_typed_refusal():
    executor = ToolExecutor(["unknown_tool"])

    result = await tool_node(
        make_state(make_call("unknown_tool")),
        executor,
    )

    message = result["messages"][0]

    assert isinstance(message, ToolMessage)
    assert message.status == "error"

    assert json.loads(message.content) == {
        "status": "refused",
        "code": "tool_execution_refused",
        "reason": "Unknown tool",
    }


# FR-061
@pytest.mark.asyncio
async def test_unauthorized_tool_does_not_execute():
    search = AsyncMock()

    executor = ToolExecutor(
        [],
        knowledge_search=search,
    )

    result = await tool_node(
        make_state(
            make_call(
                "search_knowledge_base",
                {"query": "Python"},
            )
        ),
        executor,
    )

    message = result["messages"][0]

    assert message.status == "error"
    assert json.loads(message.content)["reason"] == "Tool not allowed"

    search.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"query": ""},
        {"query": 123},
        {"query": "Python", "user_id": "another-user"},
        {"query": "Python", "allowed_tools": ["send_email"]},
    ],
)
async def test_invalid_arguments_are_refused(arguments):
    search = AsyncMock()

    executor = ToolExecutor(
        ["search_knowledge_base"],
        knowledge_search=search,
    )

    result = await tool_node(
        make_state(
            make_call("search_knowledge_base", arguments)
        ),
        executor,
    )

    message = result["messages"][0]

    assert message.status == "error"
    assert json.loads(message.content)["reason"] == (
        "Invalid search arguments"
    )

    search.assert_not_awaited()


@pytest.mark.asyncio
async def test_unimplemented_tool_returns_refusal():
    executor = ToolExecutor(["calculator"])

    result = await tool_node(
        make_state(make_call("calculator")),
        executor,
    )

    message = result["messages"][0]

    assert message.status == "error"
    assert json.loads(message.content)["reason"] == (
        "Tool not implemented"
    )


# FR-062
@pytest.mark.asyncio
async def test_multiple_results_preserve_call_ids():
    search = AsyncMock(return_value=["document"])

    executor = ToolExecutor(
        ["search_knowledge_base"],
        knowledge_search=search,
    )

    state = make_state(
        make_call(
            "search_knowledge_base",
            {"query": "Python"},
            "call-1",
        ),
        make_call(
            "search_knowledge_base",
            {"query": "FastAPI"},
            "call-2",
        ),
    )

    result = await tool_node(state, executor)

    assert [
        message.tool_call_id
        for message in result["messages"]
    ] == ["call-1", "call-2"]

    assert [
        call.args[0]
        for call in search.await_args_list
    ] == ["Python", "FastAPI"]


@pytest.mark.asyncio
async def test_duplicate_ids_prevent_execution():
    search = AsyncMock()

    executor = ToolExecutor(
        ["search_knowledge_base"],
        knowledge_search=search,
    )

    state = make_state(
        make_call(
            "search_knowledge_base",
            {"query": "Python"},
        ),
        make_call(
            "search_knowledge_base",
            {"query": "FastAPI"},
        ),
    )

    with pytest.raises(
        ToolExecutionError,
        match="Duplicate tool call ID",
    ):
        await tool_node(state, executor)

    search.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("call_id", [None, "", " "])
async def test_missing_call_id_prevents_execution(call_id):
    search = AsyncMock()

    executor = ToolExecutor(
        ["search_knowledge_base"],
        knowledge_search=search,
    )

    state = make_state(
        make_call(
            "search_knowledge_base",
            {"query": "Python"},
            call_id,
        )
    )

    with pytest.raises(
        ToolExecutionError,
        match="Missing tool call ID",
    ):
        await tool_node(state, executor)

    search.assert_not_awaited()


# FR-063
@pytest.mark.asyncio
async def test_missing_executor_fails_closed():
    state = make_state(
        make_call("search_knowledge_base")
    )

    with pytest.raises(
        ToolExecutionError,
        match="Tool executor is not configured",
    ):
        await tool_node(state, None)


@pytest.mark.asyncio
async def test_unexpected_message_type_is_rejected():
    executor = ToolExecutor([])

    with pytest.raises(
        ToolExecutionError,
        match="Expected assistant message",
    ):
        await tool_node(
            {"messages": [HumanMessage(content="Hello")]},
            executor,
        )


# FR-064
@pytest.mark.asyncio
async def test_graph_executes_non_sensitive_tool():
    search = AsyncMock(return_value=["Python document"])

    executor = ToolExecutor(
        ["search_knowledge_base"],
        knowledge_search=search,
    )

    gateway = AsyncMock(spec=LLMGateway)

    gateway.chat.return_value = LLMResponse(
        content="",
        model="mock-model",
        usage=Usage(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
        ),
        tool_calls=[
            ToolCall(
                id="call-1",
                name="search_knowledge_base",
                arguments={"query": "Python"},
            )
        ],
    )

    graph = compile_agent_graph(
        InMemorySaver(),
        gateway=gateway,
        model="mock-model",
        executor=executor,
    )

    result = await graph.ainvoke(
        {"messages": [HumanMessage(content="Explain Python")]},
        config={
            "configurable": {
                "thread_id": str(uuid4())
            }
        },
    )

    assert len(result["messages"]) == 3

    message = result["messages"][-1]

    assert isinstance(message, ToolMessage)
    assert message.tool_call_id == "call-1"
    assert message.status == "success"
    assert json.loads(message.content)["result"] == [
        "Python document"
    ]

    gateway.chat.assert_awaited_once()
    search.assert_awaited_once_with("Python")


@pytest.mark.asyncio
async def test_sensitive_email_handler_is_never_called(monkeypatch):
    from app.tools import registry
    from dataclasses import replace

    email_handler = AsyncMock()

    tools = dict(registry.TOOL_REGISTRY)

    tools["send_email"] = replace(
        tools["send_email"],
        handler=email_handler,
    )

    monkeypatch.setattr(registry, "TOOL_REGISTRY", tools)

    executor = ToolExecutor(["send_email"])

    state = make_state(
        make_call(
            "send_email",
            {
                "to": "test@example.com",
                "subject": "Test",
                "body": "Hello",
            },
        )
    )

    result = await tool_node(state, executor)

    assert result["messages"][0].status == "error"
    assert json.loads(
        result["messages"][0].content
    )["reason"] == "Tool requires approval"

    email_handler.assert_not_called()
