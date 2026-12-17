from uuid import uuid4

import pytest
from langchain_core.messages import HumanMessage, AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from app.agents.graph import compile_agent_graph
from app.checkpointer.postgres_saver import setup_checkpointer


def make_config():
    return {
        "configurable": {
            "thread_id": str(uuid4()),
        }
    }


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
async def test_message_history_preserved():
    graph = compile_agent_graph(InMemorySaver())
    config = make_config()

    await graph.ainvoke({
        "messages": [HumanMessage(content="Hello", id="m1")]
    }, config)

    result = await graph.ainvoke({
        "messages": [AIMessage(content="Hi", id="m2")]
    }, config)

    assert len(result["messages"]) == 2
    assert result["messages"][0].content == "Hello"
    assert result["messages"][1].content == "Hi"


@pytest.mark.asyncio
async def test_matching_message_id_updates_message():
    graph = compile_agent_graph(InMemorySaver())
    config = make_config()

    await graph.ainvoke({
        "messages": [HumanMessage(content="Original", id="m1")]
    }, config)

    result = await graph.ainvoke({
        "messages": [HumanMessage(content="Updated", id="m1")]
    }, config)

    assert len(result["messages"]) == 1
    assert result["messages"][0].content == "Updated"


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
async def test_postgres_state_persists_across_restart():
    config = make_config()

    cp = await setup_checkpointer()
    try:
        graph = compile_agent_graph(cp.saver)

        await graph.ainvoke({
            "messages": [HumanMessage(content="Persist me")]
        }, config)
    finally:
        await cp.close()

    new_cp = await setup_checkpointer()
    try:
        graph = compile_agent_graph(new_cp.saver)
        checkpoint = await graph.aget_state(config)

        assert len(checkpoint.values["messages"]) == 1
        assert checkpoint.values["messages"][0].content == "Persist me"
    finally:
        await new_cp.close()


@pytest.mark.asyncio
async def test_postgres_thread_isolation(agent_checkpointer):
    graph = compile_agent_graph(agent_checkpointer)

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

    assert len(state_a.values["messages"]) == 1
    assert len(state_b.values["messages"]) == 1

    assert state_a.values["messages"][0].content == "Thread A"
    assert state_b.values["messages"][0].content == "Thread B"
