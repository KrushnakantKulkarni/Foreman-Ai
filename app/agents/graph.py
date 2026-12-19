from langgraph.graph import END, START, StateGraph

from app.agents.nodes import agent_node
from app.agents.state import AgentState
from app.llm.gateway import LLMGateway


def build_agent_graph(
    gateway: LLMGateway | None = None,
    model: str | None = None,
) -> StateGraph:
    graph = StateGraph(AgentState)

    async def run_agent(state: AgentState) -> dict:
        return await agent_node(state, gateway, model)

    graph.add_node("agent", run_agent)
    graph.add_edge(START, "agent")
    graph.add_edge("agent", END)

    return graph


def compile_agent_graph(
    checkpointer,
    gateway: LLMGateway | None = None,
    model: str | None = None,
):
    return build_agent_graph(
        gateway=gateway,
        model=model,
    ).compile(checkpointer=checkpointer)
