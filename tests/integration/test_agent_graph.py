from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.messages import HumanMessage, AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from app.agents.graph import compile_agent_graph
from app.checkpointer.postgres_saver import setup_checkpointer
from app.llm.gateway import LLMGateway
from app.llm.models import LLMResponse, Usage


def make_config():
    return {
        "configurable": {
            "thread_id": str(uuid4()),
        }
    }


@pytest.fixture
def gateway():
    mock = AsyncMock(spec=LLMGateway)
    mock.chat.return_value = LLMResponse(
        content="Mock answer",
        model="mock-model",
        usage=Usage(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
        ),
    )
    return mock


@pytest.fixture
async def agent_checkpointer():
    cp = await setup_checkpointer()
    try:
        yield cp.saver
    finally:
        await cp.close()


# FR-039, FR-041, FR-042

@pytest.mark.asyncio
async def test_empty_graph_invocation():
    graph = compile_agent_graph(InMemorySaver())

    result = await graph.ainvoke({}, make_config())

    assert result == {"messages": []}


# FR-040

@pytest.mark.asyncio
async def test_message_history_preserved(gateway):
    graph = compile_agent_graph(
        InMemorySaver(), gateway, "mock-model"
    )
    config = make_config()

    await graph.ainvoke({
        "messages": [HumanMessage(content="Hello", id="m1")]
    }, config)

    result = await graph.ainvoke({
        "messages": [AIMessage(content="Hi", id="m2")]
    }, config)

    assert len(result["messages"]) == 4
    assert [m.content for m in result["messages"]] == [
        "Hello", "Mock answer", "Hi", "Mock answer"
    ]
    assert gateway.chat.await_count == 2


@pytest.mark.asyncio
async def test_matching_message_id_updates_message(gateway):
    graph = compile_agent_graph(
        InMemorySaver(), gateway, "mock-model"
    )
    config = make_config()

    await graph.ainvoke({
        "messages": [HumanMessage(content="Original", id="m1")]
    }, config)

    result = await graph.ainvoke({
        "messages": [HumanMessage(content="Updated", id="m1")]
    }, config)

    assert len(result["messages"]) == 3
    assert [m.content for m in result["messages"]] == [
        "Updated", "Mock answer", "Mock answer"
    ]
    assert sum(m.id == "m1" for m in result["messages"]) == 1
    assert gateway.chat.await_count == 2


# FR-043

@pytest.mark.asyncio
async def test_postgres_empty_invocation(agent_checkpointer):
    graph = compile_agent_graph(agent_checkpointer)
    config = make_config()

    result = await graph.ainvoke({}, config)

    assert result == {"messages": []}

    checkpoint = await graph.aget_state(config)

    assert checkpoint.values["messages"] == []
    assert checkpoint.next == ()


@pytest.mark.asyncio
async def test_postgres_state_persists_across_restart(gateway):
    config = make_config()

    cp = await setup_checkpointer()
    try:
        graph = compile_agent_graph(
            cp.saver, gateway, "mock-model"
        )

        await graph.ainvoke({
            "messages": [HumanMessage(content="Persist me")]
        }, config)
    finally:
        await cp.close()

    new_cp = await setup_checkpointer()
    try:
        graph = compile_agent_graph(
            new_cp.saver, gateway, "mock-model"
        )
        checkpoint = await graph.aget_state(config)

        assert len(checkpoint.values["messages"]) == 2
        assert checkpoint.values["messages"][0].content == "Persist me"
        assert checkpoint.values["messages"][1].content == "Mock answer"
        assert checkpoint.next == ()
        gateway.chat.assert_awaited_once()
    finally:
        await new_cp.close()


@pytest.mark.asyncio
async def test_postgres_thread_isolation(
    agent_checkpointer, gateway
):
    graph = compile_agent_graph(
        agent_checkpointer, gateway, "mock-model"
    )

    config_a = make_config()
    config_b = make_config()

    await graph.ainvoke({
        "messages": [HumanMessage(content="Thread A")]
    }, config_a)

    await graph.ainvoke({
        "messages": [HumanMessage(content="Thread B")]
    }, config_b)

    state_a = await graph.aget_state(config_a)
    state_b = await graph.aget_state(config_b)

    assert len(state_a.values["messages"]) == 2
    assert len(state_b.values["messages"]) == 2

    assert [m.content for m in state_a.values["messages"]] == [
        "Thread A", "Mock answer"
    ]
    assert [m.content for m in state_b.values["messages"]] == [
        "Thread B", "Mock answer"
    ]

    requests = [
        call.args[0] for call in gateway.chat.await_args_list
    ]

    assert len(requests) == 2
    assert [m.content for m in requests[0].messages] == ["Thread A"]
    assert [m.content for m in requests[1].messages] == ["Thread B"]
