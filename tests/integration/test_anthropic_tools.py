from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from app.core.budget import paid_stage

import pytest
from tests.integration.test_budget_http import funded_chat, raw_resource


from app.llm.anthropic_adapter import AnthropicAdapter
from app.llm.models import LLMRequest, Message


EMAIL_ARGS = {
    "to": "demo@example.com",
    "subject": "Foreman demo",
    "body": "This is a simulated email.",
}


def make_request():
    return LLMRequest(
        messages=[
            Message(role="user", content="Send a demo email")
        ],
        model="claude-3-haiku",
    )


def make_response(*blocks):
    return SimpleNamespace(
        content=list(blocks),
        model="claude-3-haiku",
        usage=SimpleNamespace(
            input_tokens=100,
            output_tokens=50,
        ),
    )


def tool_block(name="send_email", arguments=None):
    return SimpleNamespace(
        type="tool_use",
        id="toolu_test_001",
        name=name,
        input=EMAIL_ARGS.copy() if arguments is None else arguments,
    )


@pytest.fixture
def mock_client(funded_chat):
    with patch(
        "app.llm.anthropic_adapter.AsyncAnthropic"
    ) as client:
        client.return_value.messages.create = AsyncMock()
        raw_resource(client.return_value.messages, "anthropic")
        yield client.return_value


@pytest.mark.asyncio
async def test_allowed_email_schema(mock_client):
    mock_client.messages.create.return_value = make_response(
        SimpleNamespace(type="text", text="Hello")
    )

    adapter = AnthropicAdapter(
        api_key="test-key",
        allowed_tools=frozenset({"send_email"}),
    )

    await adapter.chat(make_request())

    kwargs = mock_client.messages.create.call_args.kwargs
    tools = kwargs["tools"]

    assert len(tools) == 1
    assert tools[0]["name"] == "send_email"

    schema = tools[0]["input_schema"]
    assert set(schema["required"]) == {"to", "subject", "body"}
    assert schema["additionalProperties"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "allowed_tools",
    [
        frozenset(),
        frozenset({"web_search"}),
        frozenset({"calculator", "code_interpreter"}),
    ],
)
async def test_unavailable_tools_not_advertised(
    mock_client, allowed_tools
):
    mock_client.messages.create.return_value = make_response(
        SimpleNamespace(type="text", text="Hello")
    )

    adapter = AnthropicAdapter(
        api_key="test-key",
        allowed_tools=allowed_tools,
    )

    await adapter.chat(make_request())

    kwargs = mock_client.messages.create.call_args.kwargs
    assert not kwargs.get("tools")


@pytest.mark.asyncio
async def test_authorized_rag_schema_and_proposal(mock_client, funded_chat):
    from app.llm.anthropic_adapter import LLMError
    mock_client.messages.create.return_value = make_response(
        tool_block("search_knowledge_base", {"query": "accounting"})
    )
    adapter = AnthropicAdapter(api_key="test-key", allowed_tools=frozenset({"search_knowledge_base"}))
    result = await adapter.chat(make_request())
    schema = mock_client.messages.create.call_args.kwargs["tools"][0]["input_schema"]
    assert schema == {"type": "object", "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 1000}}, "required": ["query"], "additionalProperties": False}
    assert result.tool_calls[0].arguments == {"query": "accounting"}
    mock_client.messages.create.return_value = make_response(tool_block("search_knowledge_base", {"query": "x", "user_id": "foreign"}))
    with paid_stage(funded_chat, uuid4(), "chat"), pytest.raises(LLMError, match="Invalid tool arguments"):
        await adapter.chat(make_request())


@pytest.mark.asyncio
async def test_multiple_or_mixed_rag_proposals_rejected(mock_client, funded_chat):
    from app.llm.anthropic_adapter import LLMError
    rag1 = tool_block("search_knowledge_base", {"query": "one"})
    rag2 = tool_block("search_knowledge_base", {"query": "two"})
    rag2.id = "toolu_test_002"
    adapter = AnthropicAdapter(api_key="test-key", allowed_tools=frozenset({"search_knowledge_base", "send_email"}))
    mock_client.messages.create.return_value = make_response(rag1, rag2)
    with pytest.raises(LLMError, match="knowledge-base proposal batch"):
        await adapter.chat(make_request())
    email = tool_block()
    email.id = "toolu_test_003"
    mock_client.messages.create.return_value = make_response(rag1, email)
    with paid_stage(funded_chat, uuid4(), "chat"), pytest.raises(LLMError, match="knowledge-base proposal batch"):
        await adapter.chat(make_request())


@pytest.mark.asyncio
async def test_native_tool_call_translation(mock_client):
    mock_client.messages.create.return_value = make_response(
        SimpleNamespace(
            type="text",
            text="Approval is required.",
        ),
        tool_block(),
    )

    adapter = AnthropicAdapter(
        api_key="test-key",
        allowed_tools=frozenset({"send_email"}),
    )

    response = await adapter.chat(make_request())

    assert response.provider == "anthropic"
    assert response.content == "Approval is required."
    assert response.usage.total_tokens == 150
    assert len(response.tool_calls) == 1

    call = response.tool_calls[0]

    assert call.id == "toolu_test_001"
    assert call.name == "send_email"
    assert call.arguments == EMAIL_ARGS


@pytest.mark.asyncio
async def test_tool_only_response(mock_client):
    mock_client.messages.create.return_value = make_response(
        tool_block()
    )

    adapter = AnthropicAdapter(
        api_key="test-key",
        allowed_tools=frozenset({"send_email"}),
    )

    response = await adapter.chat(make_request())

    assert response.content == ""
    assert len(response.tool_calls) == 1


@pytest.mark.asyncio
async def test_text_only_response(mock_client):
    mock_client.messages.create.return_value = make_response(
        SimpleNamespace(type="text", text="Hello"),
        SimpleNamespace(type="text", text="World"),
    )

    adapter = AnthropicAdapter(api_key="test-key")

    response = await adapter.chat(make_request())

    assert response.content == "Hello\nWorld"
    assert response.tool_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,allowed_tools",
    [
        ("send_email", frozenset()),
        ("search_knowledge_base", frozenset()),
        ("search_knowledge_base", frozenset({"send_email"})),
        ("unknown_tool", frozenset({"send_email"})),
        ("code_interpreter", frozenset({"code_interpreter"})),
    ],
)
async def test_unauthorized_tool_proposals(
    mock_client, name, allowed_tools
):
    from app.llm.anthropic_adapter import LLMError

    mock_client.messages.create.return_value = make_response(
        tool_block(name=name, arguments={"query": "valid query"} if name == "search_knowledge_base" else None)
    )

    adapter = AnthropicAdapter(
        api_key="test-key",
        allowed_tools=allowed_tools,
    )

    with pytest.raises(LLMError, match="Unexpected tool proposal"):
        await adapter.chat(make_request())
    assert all(tool["name"] != "search_knowledge_base"
               for tool in mock_client.messages.create.call_args.kwargs.get("tools", []))


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {}, {"query": " "}, {"query": 42}, {"query": "x" * 1001},
    {"query": "valid", "user_id": "foreign"},
    {"query": "valid", "upload_id": "foreign"},
    {"query": "valid", "provider": "other"},
    {"query": "valid", "permissions": ["send_email"]},
])
async def test_invalid_rag_arguments(mock_client, arguments):
    from app.llm.models import LLMError

    mock_client.messages.create.return_value = make_response(
        tool_block("search_knowledge_base", arguments)
    )
    adapter = AnthropicAdapter(api_key="test-key", allowed_tools=frozenset({"search_knowledge_base"}))
    with pytest.raises(LLMError, match="Invalid tool arguments"):
        await adapter.chat(make_request())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"to": "demo@example.com", "subject": "Test"},
        {**EMAIL_ARGS, "user_id": "foreign-user"},
        {**EMAIL_ARGS, "to": 123},
        {**EMAIL_ARGS, "subject": ""},
        {**EMAIL_ARGS, "body": "   "},
        {**EMAIL_ARGS, "to": None},
        ["invalid"],
        "invalid",
    ],
)
async def test_malformed_tool_arguments(mock_client, arguments):
    from app.llm.anthropic_adapter import LLMError

    mock_client.messages.create.return_value = make_response(
        tool_block(arguments=arguments)
    )

    adapter = AnthropicAdapter(
        api_key="test-key",
        allowed_tools=frozenset({"send_email"}),
    )

    with pytest.raises(LLMError, match="Invalid tool arguments"):
        await adapter.chat(make_request())


@pytest.mark.asyncio
async def test_duplicate_tool_call_ids(mock_client):
    from app.llm.anthropic_adapter import LLMError

    mock_client.messages.create.return_value = make_response(
        tool_block(),
        tool_block(),
    )

    adapter = AnthropicAdapter(
        api_key="test-key",
        allowed_tools=frozenset({"send_email"}),
    )

    with pytest.raises(LLMError, match="Invalid tool call ID"):
        await adapter.chat(make_request())


@pytest.mark.asyncio
@pytest.mark.parametrize("call_id", ["", "   ", None, 123])
async def test_invalid_tool_call_id(mock_client, call_id):
    from app.llm.anthropic_adapter import LLMError

    block = tool_block()
    block.id = call_id

    mock_client.messages.create.return_value = make_response(block)

    adapter = AnthropicAdapter(
        api_key="test-key",
        allowed_tools=frozenset({"send_email"}),
    )

    with pytest.raises(LLMError, match="Invalid tool call ID"):
        await adapter.chat(make_request())


@pytest.mark.asyncio
async def test_anthropic_sdk_signature_compatibility(funded_chat):
    """Enforce the installed SDK's actual messages.create contract."""
    from types import SimpleNamespace
    from unittest.mock import create_autospec, patch

    from anthropic.resources.messages import AsyncMessages
    from app.llm.anthropic_adapter import AnthropicAdapter
    from app.llm.models import LLMRequest, Message

    with patch("app.llm.anthropic_adapter.AsyncAnthropic") as mock_client:
        create = create_autospec(
            AsyncMessages.create,
            instance=True,
        )

        create.return_value = SimpleNamespace(
            content=[
                SimpleNamespace(type="text", text="FOREMAN_OK")
            ],
            model="claude-haiku-5-5",
            usage=SimpleNamespace(
                input_tokens=10,
                output_tokens=5,
            ),
        )

        async def create_message(**kwargs):
            return create(None, **kwargs)

        mock_client.return_value.messages.create = create_message
        raw_resource(mock_client.return_value.messages, "anthropic")

        adapter = AnthropicAdapter(api_key="test-key")

        result = await adapter.chat(
            LLMRequest(
                model="claude-haiku-5-5",
                messages=[
                    Message(role="user", content="Reply briefly.")
                ],
            )
        )

        assert result.content == "FOREMAN_OK"
        assert result.provider == "anthropic"
        create.assert_called_once()
