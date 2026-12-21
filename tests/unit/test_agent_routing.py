from copy import deepcopy
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END

from app.agents.graph import compile_agent_graph
from app.agents.routing import route_agent
from app.llm.gateway import LLMGateway
from app.llm.models import LLMResponse, ToolCall, Usage
from app.tools.registry import ToolExecutionError, ToolExecutor


def make_call(name, call_id="call-1"):
    return {
        "name": name,
        "args": {},
        "id": call_id,
        "type": "tool_call",
    }


def make_state(*calls):
    return {
        "messages": [
            AIMessage(content="", tool_calls=list(calls))
        ]
    }


# FR-051
def test_empty_state_routes_to_end():
    assert route_agent({"messages": []}) == END


def test_final_answer_routes_to_end():
    state = {
        "messages": [AIMessage(content="Final answer")]
    }
    assert route_agent(state) == END


# FR-052 and FR-053
@pytest.mark.parametrize(
    "name, expected",
    [
        ("search_knowledge_base", "tool"),
        ("calculator", "tool"),
        ("web_search", "tool"),
        ("send_email", "approval"),
        ("code_interpreter", "approval"),
    ],
)
def test_registered_tool_routing(name, expected):
    assert route_agent(make_state(make_call(name))) == expected


# FR-050
def test_routing_is_deterministic_and_does_not_mutate_state():
    state = make_state(make_call("send_email"))
    original = deepcopy(state)

    assert route_agent(state) == "approval"
    assert route_agent(state) == "approval"
    assert state == original


# FR-054
def test_unknown_tool_is_rejected():
    with pytest.raises(ToolExecutionError, match="Unknown tool"):
        route_agent(make_state(make_call("unknown_tool")))


def test_unexpected_message_type_is_rejected():
    state = {"messages": [HumanMessage(content="Hello")]}

    with pytest.raises(ToolExecutionError, match="Expected assistant"):
        route_agent(state)


@pytest.mark.parametrize("call_id", [None, "", " "])
def test_missing_call_id_is_rejected(call_id):
    state = make_state(make_call("send_email", call_id))

    with pytest.raises(ToolExecutionError, match="Missing tool call ID"):
        route_agent(state)


def test_duplicate_call_ids_are_rejected():
    state = make_state(
        make_call("search_knowledge_base"),
        make_call("send_email"),
    )

    with pytest.raises(ToolExecutionError, match="Duplicate tool call ID"):
        route_agent(state)


def test_invalid_tool_calls_are_rejected():
    state = {
        "messages": [
            AIMessage(
                content="",
                invalid_tool_calls=[
                    {
                        "name": "send_email",
                        "args": "invalid-json",
                        "id": "call-1",
                        "error": "Invalid JSON",
                        "type": "invalid_tool_call",
                    }
                ],
            )
        ]
    }

    with pytest.raises(ToolExecutionError, match="Invalid tool calls"):
        route_agent(state)


def test_invalid_tool_arguments_are_rejected():
    state = make_state(make_call("send_email"))
    state["messages"][-1].tool_calls[0]["args"] = "invalid"

    with pytest.raises(ToolExecutionError, match="Invalid tool arguments"):
        route_agent(state)


def test_invalid_tool_name_is_rejected():
    state = make_state(make_call(""))

    with pytest.raises(ToolExecutionError, match="Invalid tool name"):
        route_agent(state)


# FR-055
@pytest.mark.parametrize(
    "names",
    [
        ["search_knowledge_base", "send_email"],
        ["send_email", "search_knowledge_base"],
    ],
)
def test_sensitive_tool_takes_priority(names):
    state = make_state(
        make_call(names[0], "call-1"),
        make_call(names[1], "call-2"),
    )

    assert route_agent(state) == "approval"


def test_multiple_non_sensitive_tools_route_to_tool():
    state = make_state(
        make_call("calculator", "call-1"),
        make_call("search_knowledge_base", "call-2"),
    )

    assert route_agent(state) == "tool"


@pytest.mark.parametrize(
    "names",
    [
        ["send_email", "unknown_tool"],
        ["unknown_tool", "send_email"],
    ],
)
def test_sensitive_tool_does_not_bypass_validation(names):
    state = make_state(
        make_call(names[0], "call-1"),
        make_call(names[1], "call-2"),
    )

    with pytest.raises(ToolExecutionError, match="Unknown tool"):
        route_agent(state)


# FR-056
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "names, expected_nodes",
    [
        ([], ["agent"]),
        (["search_knowledge_base"], ["agent", "tool"]),
        (["send_email"], ["agent", "__interrupt__"]),
        (
            ["search_knowledge_base", "send_email"],
            ["agent", "__interrupt__"],
        ),
    ],
)
async def test_compiled_graph_executes_correct_branch(
    names, expected_nodes
):
    gateway = AsyncMock(spec=LLMGateway)

    gateway.chat.return_value = LLMResponse(
        content="Mock answer",
        model="mock-model",
        usage=Usage(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
        ),
        tool_calls=[
            ToolCall(
                id=f"call-{index}",
                name=name,
                arguments={"query": "Python"} if name == "search_knowledge_base" else {},
            )
            for index, name in enumerate(names)
        ],
    )

    search_handler = AsyncMock(return_value=["document"])

    graph = compile_agent_graph(
        InMemorySaver(),
        gateway=gateway,
        model="mock-model",
        executor=ToolExecutor(
            ["search_knowledge_base"],
            knowledge_search=search_handler,
        ),
    )

    config = {
        "configurable": {
            "thread_id": str(uuid4())
        }
    }

    executed_nodes = []

    async for update in graph.astream(
        {"messages": [HumanMessage(content="Hello")]},
        config=config,
        stream_mode="updates",
    ):
        executed_nodes.extend(update.keys())

    assert executed_nodes == expected_nodes
    gateway.chat.assert_awaited_once()

    snapshot = await graph.aget_state(config)

    if "__interrupt__" in expected_nodes:
        assert snapshot.next == ("approval",)

        interruptions = [
            interruption
            for task in snapshot.tasks
            for interruption in task.interrupts
        ]

        assert len(interruptions) == 1

        payload = interruptions[0].value

        assert payload["type"] == "human_approval_required"

        assert payload["tool_calls"] == [
            {
                "id": f"call-{index}",
                "name": name,
                "arguments": (
                    {"query": "Python"}
                    if name == "search_knowledge_base"
                    else {}
                ),
            }
            for index, name in enumerate(names)
        ]

        assert "approval_decision" not in snapshot.values
    else:
        assert snapshot.next == ()
    messages = snapshot.values["messages"]
    tool_executed = "tool" in expected_nodes

    assert len(messages) == (3 if tool_executed else 2)
    assert messages[1].content == "Mock answer"

    assert [
        call["name"]
        for call in messages[1].tool_calls
    ] == names

    if not tool_executed:
        search_handler.assert_not_awaited()

    if tool_executed:
        search_handler.assert_awaited_once_with("Python")
        assert isinstance(messages[-1], ToolMessage)
        assert messages[-1].status == "success"
        assert messages[-1].tool_call_id == "call-0"
