from langgraph.graph import END, START, StateGraph

from app.agents.state import AgentState


def agent_node(state: AgentState) -> dict:
    """Placeholder node for future agent reasoning."""
    return {"messages": []}


def build_agent_graph() -> StateGraph:
    graph = StateGraph(AgentState)

    graph.add_node("agent", agent_node)
    graph.add_edge(START, "agent")
    graph.add_edge("agent", END)

    return graph


def compile_agent_graph(checkpointer):
    return build_agent_graph().compile(
        checkpointer=checkpointer,
    )
