import pytest

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)

from app.agents.history import (
    assistant_response,
    public_history,
)


def test_assistant_response_returns_text():
    messages = [
        HumanMessage(content="Hello"),
        AIMessage(content="Hello from Foreman"),
    ]

    assert assistant_response(messages) == "Hello from Foreman"


@pytest.mark.parametrize(
    "messages",
    [
        [],
        [HumanMessage(content="Hello")],
        [ToolMessage(content="Private result", tool_call_id="1")],
        [AIMessage(content="", tool_calls=[
            {
                "name": "send_email",
                "args": {"body": "Private email"},
                "id": "1",
            }
        ])],
    ],
)
def test_no_false_assistant_response(messages):
    assert assistant_response(messages) is None


def test_history_excludes_internal_data():
    messages = [
        SystemMessage(content="Private system instructions"),
        HumanMessage(content="Hello"),
        AIMessage(
            content="Hello from Foreman",
            response_metadata={"private": "provider metadata"},
        ),
        AIMessage(
            content="Internal proposal",
            tool_calls=[
                {
                    "name": "send_email",
                    "args": {"body": "Private email"},
                    "id": "1",
                }
            ],
        ),
        ToolMessage(
            content="Private tool result",
            tool_call_id="1",
        ),
    ]

    assert public_history(messages) == [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hello from Foreman"},
    ]


def test_history_preserves_message_order():
    messages = [
        HumanMessage(content="First question"),
        AIMessage(content="First answer"),
        HumanMessage(content="Second question"),
        AIMessage(content="Second answer"),
    ]

    assert [item["content"] for item in public_history(messages)] == [
        "First question",
        "First answer",
        "Second question",
        "Second answer",
    ]


def test_text_history_is_supported():
    from langchain_core.messages import (
        HumanMessage, AIMessage, SystemMessage
    )
    from app.agents.history import supports_text_history

    assert supports_text_history([])
    assert supports_text_history([
        SystemMessage(content="Be helpful"),
        HumanMessage(content="Hello"),
        AIMessage(content="Hello there"),
    ])


def test_tool_result_history_is_unsupported():
    from langchain_core.messages import ToolMessage
    from app.agents.history import supports_text_history

    assert not supports_text_history([
        ToolMessage(
            content="Tool result",
            tool_call_id="call-1",
        )
    ])


def test_tool_proposal_history_is_unsupported():
    from langchain_core.messages import AIMessage
    from app.agents.history import supports_text_history

    assert not supports_text_history([
        AIMessage(
            content="",
            tool_calls=[{
                "id": "call-1",
                "name": "send_email",
                "args": {},
            }],
        )
    ])


def test_non_text_history_is_unsupported():
    from langchain_core.messages import HumanMessage
    from app.agents.history import supports_text_history

    assert not supports_text_history([
        HumanMessage(
            content=[{"type": "text", "text": "Hello"}]
        )
    ])
