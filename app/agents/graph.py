from langgraph.graph import END, START, StateGraph

from app.agents.nodes import (
    agent_node,
    human_approval_node,
    tool_node,
    synthesis_node,
)
from app.agents.routing import route_agent
from app.agents.state import AgentState
from app.llm.gateway import LLMGateway
from app.tools.registry import ToolExecutor
from langchain_core.messages import ToolMessage


def build_agent_graph(
    gateway: LLMGateway | None = None,
    model: str | None = None,
    executor: ToolExecutor | None = None,
    synthesis_gateway: LLMGateway | None = None,
) -> StateGraph:
    graph = StateGraph(AgentState)

    async def run_agent(state: AgentState) -> dict:
        return await agent_node(state, gateway, model)

    async def run_tool(state: AgentState) -> dict:
        return await tool_node(state, executor)

    async def run_synthesis(state: AgentState) -> dict:
        if synthesis_gateway is None or not model:
            raise ValueError("Tool-free synthesis gateway is not configured")
        return await synthesis_node(state, synthesis_gateway, model)

    def after_tool(state: AgentState):
        messages = state.get("messages", [])
        return "synthesis" if synthesis_gateway is not None and messages and isinstance(messages[-1], ToolMessage) and messages[-1].name == "search_knowledge_base" else END

    graph.add_node("agent", run_agent)
    graph.add_node("tool", run_tool)
    graph.add_node("approval", human_approval_node)
    if synthesis_gateway is not None:
        graph.add_node("synthesis", run_synthesis)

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

    tool_edges = {END: END}
    if synthesis_gateway is not None:
        tool_edges["synthesis"] = "synthesis"
        graph.add_edge("synthesis", END)
    graph.add_conditional_edges("tool", after_tool, tool_edges)
    graph.add_edge("approval", END)

    return graph


def compile_agent_graph(
    checkpointer,
    gateway: LLMGateway | None = None,
    model: str | None = None,
    executor: ToolExecutor | None = None,
    synthesis_gateway: LLMGateway | None = None,
):
    return build_agent_graph(
        gateway=gateway,
        model=model,
        executor=executor,
        synthesis_gateway=synthesis_gateway,
    ).compile(checkpointer=checkpointer)
