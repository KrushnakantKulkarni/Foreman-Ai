from langgraph.graph import END, START, StateGraph

from app.agents.nodes import agent_node, tool_node
from app.agents.routing import route_agent
from app.agents.state import AgentState
from app.llm.gateway import LLMGateway
from app.tools.registry import ToolExecutor


async def approval_node(state: AgentState) -> dict:
    """Routing placeholder; approval is not implemented."""
    return {"messages": []}


def build_agent_graph(
    gateway: LLMGateway | None = None,
    model: str | None = None,
    executor: ToolExecutor | None = None,
) -> StateGraph:
    graph = StateGraph(AgentState)

    async def run_agent(state: AgentState) -> dict:
        return await agent_node(state, gateway, model)

    async def run_tool(state: AgentState) -> dict:
        return await tool_node(state, executor)

    graph.add_node("agent", run_agent)
    graph.add_node("tool", run_tool)
    graph.add_node("approval", approval_node)

    graph.add_edge(START, "agent")

    graph.add_conditional_edges(
        "agent",
        route_agent,
        {
            END: END,
            "tool": "tool",
            "approval": "approval",
        },
    )

    graph.add_edge("tool", END)
    graph.add_edge("approval", END)

    return graph


def compile_agent_graph(
    checkpointer,
    gateway: LLMGateway | None = None,
    model: str | None = None,
    executor: ToolExecutor | None = None,
):
    return build_agent_graph(
        gateway=gateway,
        model=model,
        executor=executor,
    ).compile(checkpointer=checkpointer)
