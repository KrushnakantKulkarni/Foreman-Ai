"""
Integration tests for LangGraph checkpointing.
"""

import pytest
from langgraph.graph import StateGraph, END
from typing import TypedDict

from app.checkpointer.postgres_saver import setup_checkpointer, CheckpointerWrapper


class AgentState(TypedDict):
    """Simple state for testing checkpointing."""
    counter: int
    messages: list[str]


def node_a(state: AgentState) -> AgentState:
    """First node: increment counter and add message."""
    return {
        "counter": state["counter"] + 1,
        "messages": state["messages"] + ["Node A executed"],
    }


def node_b(state: AgentState) -> AgentState:
    """Second node: increment counter and add message."""
    return {
        "counter": state["counter"] + 1,
        "messages": state["messages"] + ["Node B executed"],
    }


def build_test_graph() -> StateGraph:
    """Build a simple test graph: A -> B -> END."""
    graph = StateGraph(AgentState)
    graph.add_node("node_a", node_a)
    graph.add_node("node_b", node_b)
    graph.set_entry_point("node_a")
    graph.add_edge("node_a", "node_b")
    graph.add_edge("node_b", END)
    return graph


@pytest.fixture
async def checkpointer():
    """Initialize checkpointer and create tables."""
    cp = await setup_checkpointer()
    yield cp
    await cp.close()


@pytest.mark.asyncio
async def test_checkpoint_state_persists_across_restart(checkpointer: CheckpointerWrapper):
    """
    Test that state survives simulated process death.
    """
    graph = build_test_graph()
    compiled_graph = graph.compile(checkpointer=checkpointer.saver)
    
    initial_state = {
        "counter": 0,
        "messages": [],
    }
    
    thread_id = "test-thread-1"
    config = {"configurable": {"thread_id": thread_id}}
    
    final_state = await compiled_graph.ainvoke(initial_state, config)
    
    assert final_state["counter"] == 2
    assert len(final_state["messages"]) == 2
    assert "Node A executed" in final_state["messages"]
    assert "Node B executed" in final_state["messages"]
    
    # Simulate process death: close the checkpointer
    await checkpointer.close()
    
    # Create a new checkpointer instance (simulating process restart)
    new_checkpointer = await setup_checkpointer()
    
    try:
        # Build graph with new checkpointer
        new_graph = build_test_graph()
        new_compiled_graph = new_graph.compile(checkpointer=new_checkpointer.saver)
        
        # Get the checkpoint state
        checkpoint_state = await new_compiled_graph.aget_state(config)
        
        # Verify state was persisted
        assert checkpoint_state is not None, "Checkpoint should exist"
        assert checkpoint_state.values["counter"] == 2, "Counter should be persisted"
        assert len(checkpoint_state.values["messages"]) == 2, "Messages should be persisted"
        
    finally:
        # Cleanup
        await new_checkpointer.close()


@pytest.mark.asyncio
async def test_multiple_threads_isolated(checkpointer: CheckpointerWrapper):
    """
    Test that multiple threads can run concurrently without interference.
    """
    graph = build_test_graph()
    compiled_graph = graph.compile(checkpointer=checkpointer.saver)
    
    # Thread A
    thread_a_config = {"configurable": {"thread_id": "thread-a"}}
    state_a = await compiled_graph.ainvoke({"counter": 0, "messages": []}, thread_a_config)
    
    # Thread B
    thread_b_config = {"configurable": {"thread_id": "thread-b"}}
    state_b = await compiled_graph.ainvoke({"counter": 10, "messages": ["start"]}, thread_b_config)
    
    # Verify isolation
    assert state_a["counter"] == 2, "Thread A should have counter=2"
    assert state_b["counter"] == 12, "Thread B should have counter=12 (started at 10)"
    
    # Verify Thread A's state is unchanged
    checkpoint_a = await compiled_graph.aget_state(thread_a_config)
    assert checkpoint_a.values["counter"] == 2, "Thread A checkpoint should be unchanged"
    
    # Verify Thread B's state is unchanged
    checkpoint_b = await compiled_graph.aget_state(thread_b_config)
    assert checkpoint_b.values["counter"] == 12, "Thread B checkpoint should be unchanged"