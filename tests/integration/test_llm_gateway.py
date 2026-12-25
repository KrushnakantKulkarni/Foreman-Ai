"""
Mocked eval suite for the LLM gateway.

30 test cases that prove the OpenAI adapter works correctly without making
any real API calls. All tests use unittest.mock.AsyncMock to mock the
OpenAI client, ensuring tests are fast, deterministic, and free.

Categories:
1. Basic Completion (5 tests)
2. System Prompts (3 tests)
3. Multi-turn Conversations (4 tests)
4. Error Handling (5 tests)
5. Model Selection (3 tests)
6. Edge Cases (5 tests)
7. Request Validation (5 tests)
"""

import pytest
from app.core.budget import BudgetError
from tests.integration.test_budget_http import funded_chat, raw_resource

from unittest.mock import AsyncMock, patch, MagicMock

from openai import (
    RateLimitError as OpenAIRateLimitError,
    AuthenticationError as OpenAIAuthError,
    APITimeoutError as OpenAITimeoutError,
    APIError,
)

from app.llm.openai_adapter import OpenAIAdapter
from app.llm.models import (
    LLMRequest,
    LLMResponse,
    Message,
    Usage,
    RateLimitError,
    AuthenticationError,
    TimeoutError,
    LLMError,
)


# ─────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────

def make_mock_response(
    content: str = "Hello",
    model: str = "gpt-4",
    prompt_tokens: int = 10,
    completion_tokens: int = 5,
) -> MagicMock:
    """Build a mock OpenAI chat completion response."""
    mock_choice = MagicMock()
    mock_choice.message.content = content

    mock_usage = MagicMock()
    mock_usage.prompt_tokens = prompt_tokens
    mock_usage.completion_tokens = completion_tokens
    mock_usage.total_tokens = prompt_tokens + completion_tokens

    mock_response = MagicMock()
    mock_response.choices = [mock_choice]
    mock_response.model = model
    mock_response.usage = mock_usage

    return mock_response


# ─────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────

@pytest.fixture
def mock_openai():
    """Patch AsyncOpenAI so no real API calls happen."""
    with patch("app.llm.openai_adapter.AsyncOpenAI") as MockClient:
        mock_instance = AsyncMock()
        MockClient.return_value = mock_instance
        yield mock_instance


@pytest.fixture
def adapter(mock_openai, funded_chat):
    raw_resource(mock_openai.chat.completions, 'openai')
    """Create an OpenAIAdapter with a mocked client."""
    return OpenAIAdapter(api_key="test-key")


def make_request(
    messages: list[Message] | None = None,
    model: str = "gpt-4",
    temperature: float = 0.7,
    max_tokens: int = 1000,
) -> LLMRequest:
    """Helper to build an LLMRequest."""
    if messages is None:
        messages = [Message(role="user", content="Hello")]
    return LLMRequest(
        messages=messages,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
    )


# ─────────────────────────────────────────────────────────────
# Category 1: Basic Completion (5 tests)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_01_basic_completion_returns_content(adapter, mock_openai):
    """Single user message returns the expected content."""
    mock_openai.chat.completions.create.return_value = make_mock_response(content="Hi there")
    response = await adapter.chat(make_request())
    assert response.content == "Hi there"


@pytest.mark.asyncio
async def test_02_response_includes_model_name(adapter, mock_openai):
    """Response includes the model name from OpenAI."""
    mock_openai.chat.completions.create.return_value = make_mock_response(model="gpt-4-turbo")
    response = await adapter.chat(make_request())
    assert response.model == "gpt-4-turbo"
    assert response.provider == "openai"


@pytest.mark.asyncio
async def test_03_response_includes_usage_stats(adapter, mock_openai):
    """Response includes accurate token usage statistics."""
    mock_openai.chat.completions.create.return_value = make_mock_response(
        prompt_tokens=100, completion_tokens=50
    )
    response = await adapter.chat(make_request())
    assert response.usage.prompt_tokens == 100
    assert response.usage.completion_tokens == 50
    assert response.usage.total_tokens == 150


@pytest.mark.asyncio
async def test_04_temperature_is_passed_through(adapter, mock_openai):
    """Custom temperature is forwarded to OpenAI."""
    mock_openai.chat.completions.create.return_value = make_mock_response()
    await adapter.chat(make_request(temperature=0.2))
    call_kwargs = mock_openai.chat.completions.create.call_args.kwargs
    assert call_kwargs["temperature"] == 0.2


@pytest.mark.asyncio
async def test_05_max_tokens_is_passed_through(adapter, mock_openai):
    """Custom max_tokens is forwarded to OpenAI."""
    mock_openai.chat.completions.create.return_value = make_mock_response()
    await adapter.chat(make_request(max_tokens=500))
    call_kwargs = mock_openai.chat.completions.create.call_args.kwargs
    assert call_kwargs["max_tokens"] == 500


# ─────────────────────────────────────────────────────────────
# Category 2: System Prompts (3 tests)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_06_system_message_is_included(adapter, mock_openai):
    """System message is forwarded to OpenAI."""
    mock_openai.chat.completions.create.return_value = make_mock_response()
    messages = [
        Message(role="system", content="You are helpful"),
        Message(role="user", content="Hi"),
    ]
    await adapter.chat(make_request(messages=messages))
    call_kwargs = mock_openai.chat.completions.create.call_args.kwargs
    assert call_kwargs["messages"][0] == {"role": "system", "content": "You are helpful"}


@pytest.mark.asyncio
async def test_07_system_plus_user_combo(adapter, mock_openai):
    """System + user messages are both forwarded in order."""
    mock_openai.chat.completions.create.return_value = make_mock_response()
    messages = [
        Message(role="system", content="Be concise"),
        Message(role="user", content="Explain Python"),
    ]
    await adapter.chat(make_request(messages=messages))
    call_kwargs = mock_openai.chat.completions.create.call_args.kwargs
    assert len(call_kwargs["messages"]) == 2
    assert call_kwargs["messages"][1]["role"] == "user"


@pytest.mark.asyncio
async def test_08_assistant_message_in_history(adapter, mock_openai):
    """Assistant message in history is forwarded correctly."""
    mock_openai.chat.completions.create.return_value = make_mock_response()
    messages = [
        Message(role="user", content="Hi"),
        Message(role="assistant", content="Hello!"),
        Message(role="user", content="Thanks"),
    ]
    await adapter.chat(make_request(messages=messages))
    call_kwargs = mock_openai.chat.completions.create.call_args.kwargs
    assert call_kwargs["messages"][1] == {"role": "assistant", "content": "Hello!"}


# ─────────────────────────────────────────────────────────────
# Category 3: Multi-turn Conversations (4 tests)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_09_two_turn_conversation(adapter, mock_openai):
    """Two-turn conversation (user → assistant → user) works."""
    mock_openai.chat.completions.create.return_value = make_mock_response(content="Second reply")
    messages = [
        Message(role="user", content="First"),
        Message(role="assistant", content="First reply"),
        Message(role="user", content="Second"),
    ]
    response = await adapter.chat(make_request(messages=messages))
    assert response.content == "Second reply"
    call_kwargs = mock_openai.chat.completions.create.call_args.kwargs
    assert len(call_kwargs["messages"]) == 3


@pytest.mark.asyncio
async def test_10_three_turn_conversation(adapter, mock_openai):
    """Three-turn conversation preserves full history."""
    mock_openai.chat.completions.create.return_value = make_mock_response()
    messages = [
        Message(role="user", content="Turn 1"),
        Message(role="assistant", content="Reply 1"),
        Message(role="user", content="Turn 2"),
        Message(role="assistant", content="Reply 2"),
        Message(role="user", content="Turn 3"),
    ]
    await adapter.chat(make_request(messages=messages))
    call_kwargs = mock_openai.chat.completions.create.call_args.kwargs
    assert len(call_kwargs["messages"]) == 5


@pytest.mark.asyncio
async def test_11_long_conversation(adapter, mock_openai):
    """Long conversation (10 messages) is handled correctly."""
    mock_openai.chat.completions.create.return_value = make_mock_response()
    messages = []
    for i in range(10):
        role = "user" if i % 2 == 0 else "assistant"
        messages.append(Message(role=role, content=f"Message {i}"))
    await adapter.chat(make_request(messages=messages))
    call_kwargs = mock_openai.chat.completions.create.call_args.kwargs
    assert len(call_kwargs["messages"]) == 10


@pytest.mark.asyncio
async def test_12_empty_content_in_message(adapter, mock_openai):
    """Empty content in a message is forwarded as-is."""
    mock_openai.chat.completions.create.return_value = make_mock_response()
    messages = [Message(role="user", content="")]
    await adapter.chat(make_request(messages=messages))
    call_kwargs = mock_openai.chat.completions.create.call_args.kwargs
    assert call_kwargs["messages"][0]["content"] == ""


# ─────────────────────────────────────────────────────────────
# Category 4: Error Handling (5 tests)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_13_rate_limit_error(adapter, mock_openai):
    """OpenAI rate limit → our RateLimitError."""
    mock_openai.chat.completions.create.side_effect = OpenAIRateLimitError(
        message="rate limited", response=MagicMock(), body=None
    )
    with pytest.raises(RateLimitError):
        await adapter.chat(make_request())


@pytest.mark.asyncio
async def test_14_auth_error(adapter, mock_openai):
    """OpenAI auth failure → our AuthenticationError."""
    mock_openai.chat.completions.create.side_effect = OpenAIAuthError(
        message="invalid key", response=MagicMock(), body=None
    )
    with pytest.raises(AuthenticationError):
        await adapter.chat(make_request())


@pytest.mark.asyncio
async def test_15_timeout_error(adapter, mock_openai):
    """OpenAI timeout → our TimeoutError."""
    mock_openai.chat.completions.create.side_effect = OpenAITimeoutError(
        request=MagicMock()
    )
    with pytest.raises(TimeoutError):
        await adapter.chat(make_request())


@pytest.mark.asyncio
async def test_16_generic_api_error(adapter, mock_openai):
    """Generic OpenAI API error → our LLMError."""
    mock_openai.chat.completions.create.side_effect = APIError(
        message="server error", request=MagicMock(), body=None
    )
    with pytest.raises(LLMError):
        await adapter.chat(make_request())


@pytest.mark.asyncio
async def test_17_error_sanitizes_message(adapter, mock_openai):
    """The adapter exposes only a stable provider error code."""
    mock_openai.chat.completions.create.side_effect = OpenAIRateLimitError(
        message="slow down please", response=MagicMock(), body=None
    )
    with pytest.raises(RateLimitError) as exc_info:
        await adapter.chat(make_request())
    assert str(exc_info.value) == "provider_rate_limited"


# ─────────────────────────────────────────────────────────────
# Category 5: Model Selection (3 tests)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_18_gpt4_model(adapter, mock_openai):
    """gpt-4 model is forwarded correctly."""
    mock_openai.chat.completions.create.return_value = make_mock_response()
    await adapter.chat(make_request(model="gpt-4"))
    call_kwargs = mock_openai.chat.completions.create.call_args.kwargs
    assert call_kwargs["model"] == "gpt-4"


@pytest.mark.asyncio
async def test_19_gpt35_model(adapter, mock_openai):
    """gpt-3.5-turbo model is forwarded correctly."""
    mock_openai.chat.completions.create.return_value = make_mock_response()
    await adapter.chat(make_request(model="gpt-3.5-turbo"))
    call_kwargs = mock_openai.chat.completions.create.call_args.kwargs
    assert call_kwargs["model"] == "gpt-3.5-turbo"


@pytest.mark.asyncio
async def test_20_custom_model(adapter, mock_openai):
    """Unpriced fine-tuned models are refused before dispatch."""
    mock_openai.chat.completions.create.return_value = make_mock_response()
    with pytest.raises(BudgetError, match="budget_pricing_unavailable"):
        await adapter.chat(make_request(model="ft:gpt-4:my-org:custom:abc123"))
    mock_openai.chat.completions.create.assert_not_awaited()


# ─────────────────────────────────────────────────────────────
# Category 6: Edge Cases (5 tests)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_21_empty_content_response(adapter, mock_openai):
    """Empty string content from OpenAI is handled."""
    mock_openai.chat.completions.create.return_value = make_mock_response(content="")
    response = await adapter.chat(make_request())
    assert response.content == ""


@pytest.mark.asyncio
async def test_22_none_content_response(adapter, mock_openai):
    """None content from OpenAI becomes empty string."""
    mock_openai.chat.completions.create.return_value = make_mock_response()
    mock_openai.chat.completions.create.return_value.choices[0].message.content = None
    response = await adapter.chat(make_request())
    assert response.content == ""


@pytest.mark.asyncio
async def test_23_none_usage_response(adapter, mock_openai):
    """None usage from OpenAI becomes zero usage."""
    mock_openai.chat.completions.create.return_value = make_mock_response()
    mock_openai.chat.completions.create.return_value.usage = None
    response = await adapter.chat(make_request())
    assert response.usage.prompt_tokens == 0
    assert response.usage.completion_tokens == 0
    assert response.usage.total_tokens == 0


@pytest.mark.asyncio
async def test_24_zero_tokens(adapter, mock_openai):
    """Zero token usage is handled correctly."""
    mock_openai.chat.completions.create.return_value = make_mock_response(
        prompt_tokens=0, completion_tokens=0
    )
    response = await adapter.chat(make_request())
    assert response.usage.total_tokens == 0


@pytest.mark.asyncio
async def test_25_very_long_content(adapter, mock_openai):
    """Very long content (10k chars) is handled."""
    long_content = "x" * 10000
    mock_openai.chat.completions.create.return_value = make_mock_response(content=long_content)
    response = await adapter.chat(make_request())
    assert len(response.content) == 10000


# ─────────────────────────────────────────────────────────────
# Category 7: Request Validation (5 tests)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_26_default_temperature(adapter, mock_openai):
    """Default temperature (0.7) is used when not specified."""
    mock_openai.chat.completions.create.return_value = make_mock_response()
    await adapter.chat(make_request())
    call_kwargs = mock_openai.chat.completions.create.call_args.kwargs
    assert call_kwargs["temperature"] == 0.7


@pytest.mark.asyncio
async def test_27_default_max_tokens(adapter, mock_openai):
    """Default max_tokens (1000) is used when not specified."""
    mock_openai.chat.completions.create.return_value = make_mock_response()
    await adapter.chat(make_request())
    call_kwargs = mock_openai.chat.completions.create.call_args.kwargs
    assert call_kwargs["max_tokens"] == 1000


@pytest.mark.asyncio
async def test_28_custom_temperature(adapter, mock_openai):
    """Custom temperature (1.5) is forwarded."""
    mock_openai.chat.completions.create.return_value = make_mock_response()
    await adapter.chat(make_request(temperature=1.5))
    call_kwargs = mock_openai.chat.completions.create.call_args.kwargs
    assert call_kwargs["temperature"] == 1.5


@pytest.mark.asyncio
async def test_29_custom_max_tokens(adapter, mock_openai, funded_chat):
    """Custom max_tokens below the limit is forwarded; values above 1000 are capped."""
    from uuid import uuid4
    from app.core.budget import paid_stage

    mock_openai.chat.completions.create.return_value = make_mock_response()
    await adapter.chat(make_request(max_tokens=2000))
    assert mock_openai.chat.completions.create.call_args.kwargs["max_tokens"] == 1000
    with paid_stage(funded_chat, uuid4(), "chat"):
        await adapter.chat(make_request(max_tokens=250))
    assert mock_openai.chat.completions.create.call_args.kwargs["max_tokens"] == 250


@pytest.mark.asyncio
async def test_30_messages_are_serialized_correctly(adapter, mock_openai):
    """All messages are serialized to OpenAI's dict format."""
    mock_openai.chat.completions.create.return_value = make_mock_response()
    messages = [
        Message(role="system", content="You are a bot"),
        Message(role="user", content="Hello"),
        Message(role="assistant", content="Hi!"),
        Message(role="user", content="How are you?"),
    ]
    await adapter.chat(make_request(messages=messages))
    call_kwargs = mock_openai.chat.completions.create.call_args.kwargs
    expected = [
        {"role": "system", "content": "You are a bot"},
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hi!"},
        {"role": "user", "content": "How are you?"},
    ]
    assert call_kwargs["messages"] == expected


@pytest.mark.asyncio
async def test_anthropic_response_provider(funded_chat):
    from app.llm.anthropic_adapter import AnthropicAdapter

    with patch("app.llm.anthropic_adapter.AsyncAnthropic") as MockClient:
        client = MockClient.return_value
        client.messages.create = AsyncMock(
            return_value=MagicMock(
                content=[MagicMock(text="Hello from Anthropic")],
                model="claude-3-sonnet",
                usage=MagicMock(
                    input_tokens=100,
                    output_tokens=50,
                ),
            )
        )

        raw_resource(client.messages, "anthropic")
        adapter = AnthropicAdapter(api_key="test-key")
        response = await adapter.chat(
            make_request(model="claude-3-sonnet")
        )

        assert response.provider == "anthropic"
        assert response.model == "claude-3-sonnet"
        assert response.content == "Hello from Anthropic"
        assert response.usage.total_tokens == 150

        client.messages.create.assert_awaited_once()
