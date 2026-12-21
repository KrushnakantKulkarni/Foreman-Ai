from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import InMemorySaver

from app.agents.graph import compile_agent_graph
from app.agents.nodes import agent_node
from app.agents.state import MAX_ITERATIONS, IterationLimitError
from app.llm.gateway import LLMGateway
from app.llm.models import LLMResponse, Usage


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


# FR-065
@pytest.mark.asyncio
async def test_missing_counter_defaults_to_zero(gateway):
    result = await agent_node(
        {"messages": [HumanMessage(content="Hello")]},
        gateway,
        "mock-model",
    )

    assert result["iteration_count"] == 1
    gateway.chat.assert_awaited_once()


# FR-066
@pytest.mark.asyncio
async def test_existing_counter_increments(gateway):
    state = {
        "messages": [HumanMessage(content="Hello")],
        "iteration_count": 4,
    }

    result = await agent_node(state, gateway, "mock-model")

    assert result["iteration_count"] == 5
    assert state["iteration_count"] == 4
    gateway.chat.assert_awaited_once()


# FR-067
@pytest.mark.asyncio
async def test_last_allowed_iteration(gateway):
    result = await agent_node(
        {
            "messages": [HumanMessage(content="Hello")],
            "iteration_count": MAX_ITERATIONS - 1,
        },
        gateway,
        "mock-model",
    )

    assert result["iteration_count"] == MAX_ITERATIONS
    gateway.chat.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "count",
    [MAX_ITERATIONS, MAX_ITERATIONS + 1],
)
async def test_exhausted_counter_blocks_gateway(gateway, count):
    with pytest.raises(
        IterationLimitError,
        match="Agent iteration limit reached",
    ):
        await agent_node(
            {
                "messages": [HumanMessage(content="Hello")],
                "iteration_count": count,
            },
            gateway,
            "mock-model",
        )

    gateway.chat.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "count",
    [-1, "5", 1.5, None, True, False],
)
async def test_invalid_counter_fails_closed(gateway, count):
    with pytest.raises(
        IterationLimitError,
        match="Invalid iteration count",
    ):
        await agent_node(
            {
                "messages": [HumanMessage(content="Hello")],
                "iteration_count": count,
            },
            gateway,
            "mock-model",
        )

    gateway.chat.assert_not_called()


@pytest.mark.asyncio
async def test_empty_history_does_not_increment(gateway):
    result = await agent_node(
        {"messages": [], "iteration_count": 3},
        gateway,
        "mock-model",
    )

    assert result == {"messages": []}
    gateway.chat.assert_not_called()


@pytest.mark.asyncio
async def test_gateway_failure_does_not_mutate_counter(gateway):
    gateway.chat.side_effect = RuntimeError("Provider failure")

    state = {
        "messages": [HumanMessage(content="Hello")],
        "iteration_count": 3,
    }

    with pytest.raises(RuntimeError, match="Provider failure"):
        await agent_node(state, gateway, "mock-model")

    assert state["iteration_count"] == 3
    gateway.chat.assert_awaited_once()


# FR-068, FR-072
@pytest.mark.asyncio
async def test_checkpointed_counter_blocks_eleventh_call(gateway):
    saver = InMemorySaver()

    graph = compile_agent_graph(
        saver,
        gateway=gateway,
        model="mock-model",
    )

    config = {
        "configurable": {
            "thread_id": str(uuid4()),
        },
    }

    assert MAX_ITERATIONS == 10

    for count in range(1, MAX_ITERATIONS + 1):
        result = await graph.ainvoke(
            {"messages": [HumanMessage(content="Hello")]},
            config=config,
        )

        assert result["iteration_count"] == count

    restored_graph = compile_agent_graph(
        saver,
        gateway=gateway,
        model="mock-model",
    )

    snapshot = await restored_graph.aget_state(config)

    assert snapshot.values["iteration_count"] == MAX_ITERATIONS

    with pytest.raises(
        IterationLimitError,
        match="Agent iteration limit reached",
    ):
        await restored_graph.ainvoke(
            {"messages": [HumanMessage(content="Continue")]},
            config=config,
        )

    assert gateway.chat.await_count == MAX_ITERATIONS
