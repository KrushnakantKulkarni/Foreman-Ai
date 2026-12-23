"""
Integration tests for LLM metering.

Proves that every LLM call through the gateway creates a UsageLog row
with accurate token counts and estimated USD cost.

Categories:
1. Happy Path (3 tests)
2. Field Correctness (2 tests)
3. Resilience (1 test)
4. Integration with Gateway Abstraction (2 tests)

Total: 8 tests
"""

import pytest
import uuid
from unittest.mock import AsyncMock, MagicMock, patch
from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.llm.metering import metered_chat
from app.llm.models import LLMRequest, LLMResponse, Message, Usage
from app.llm.openai_adapter import OpenAIAdapter
from app.llm.router import Router
from app.db.models import UsageLog, User
from app.db.session import AsyncSessionLocal
from app.auth.passwords import get_password_hash


# ─────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────

class MockAdapter:
    """A minimal LLMGateway implementation for testing."""
    
    def __init__(self, response: LLMResponse | None = None):
        self._response = response
    
    async def chat(self, request: LLMRequest) -> LLMResponse:
        assert self._response is not None
        return self._response


def make_response(
    content: str = "Hello",
    model: str = "gpt-4",
    prompt_tokens: int = 100,
    completion_tokens: int = 50,
) -> LLMResponse:
    """Build a standard LLMResponse for testing."""
    return LLMResponse(
        content=content,
        model=model,
        usage=Usage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
    )


def make_request(content: str = "Hi") -> LLMRequest:
    """Build a standard LLMRequest for testing."""
    return LLMRequest(
        messages=[Message(role="user", content=content)],
        model="gpt-4",
        temperature=0.7,
        max_tokens=1000,
    )


# ─────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────

@pytest.fixture
async def db_session():
    """Yields a real async DB session and cleans up after the test."""
    async with AsyncSessionLocal() as session:
        yield session
        # Cleanup: delete any UsageLog rows created during the test
        await session.execute(delete(UsageLog))
        await session.execute(delete(User))
        await session.commit()


@pytest.fixture
async def test_user(db_session: AsyncSession) -> uuid.UUID:
    """Create a test user directly in the database."""
    user = User(
        email="test-metering@example.com",
        password_hash=get_password_hash("test-password"),
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user.id


# ─────────────────────────────────────────────────────────────
# Category 1: Happy Path (3 tests)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_01_metered_chat_creates_usage_log_row(
    db_session: AsyncSession,
    test_user: uuid.UUID,
):
    """metered_chat creates a UsageLog row in the database."""
    mock_gateway = MockAdapter(response=make_response())
    
    await metered_chat(
        gateway=mock_gateway,
        request=make_request(),
        session=db_session,
        user_id=test_user,
        provider="openai",
    )
    await db_session.commit()
    
    result = await db_session.execute(select(UsageLog))
    logs = result.scalars().all()
    
    assert len(logs) == 1


@pytest.mark.asyncio
async def test_02_cost_calculated_correctly_for_known_model(
    db_session: AsyncSession,
    test_user: uuid.UUID,
):
    """Cost is calculated correctly using the pricing table."""
    # gpt-4: $0.03/1k input, $0.06/1k output
    # 100 input + 50 output = (100/1000 * 0.03) + (50/1000 * 0.06) = 0.003 + 0.003 = 0.006
    mock_gateway = MockAdapter(response=make_response(
        model="gpt-4",
        prompt_tokens=100,
        completion_tokens=50,
    ))
    
    await metered_chat(
        gateway=mock_gateway,
        request=make_request(),
        session=db_session,
        user_id=test_user,
        provider="openai",
    )
    await db_session.commit()
    
    result = await db_session.execute(select(UsageLog))
    log = result.scalars().one()
    
    assert float(log.cost_usd) == pytest.approx(0.006, rel=1e-6)


@pytest.mark.asyncio
async def test_03_unknown_model_uses_fallback_rate(
    db_session: AsyncSession,
    test_user: uuid.UUID,
):
    """Unknown model uses the fallback pricing rate."""
    # Fallback: $0.01/1k input, $0.02/1k output
    # 1000 input + 1000 output = (1000/1000 * 0.01) + (1000/1000 * 0.02) = 0.01 + 0.02 = 0.03
    mock_gateway = MockAdapter(response=make_response(
        model="gpt-5-future",
        prompt_tokens=1000,
        completion_tokens=1000,
    ))
    
    await metered_chat(
        gateway=mock_gateway,
        request=make_request(),
        session=db_session,
        user_id=test_user,
        provider="openai",
    )
    await db_session.commit()
    
    result = await db_session.execute(select(UsageLog))
    log = result.scalars().one()
    
    assert float(log.cost_usd) == pytest.approx(0.03, rel=1e-6)


# ─────────────────────────────────────────────────────────────
# Category 2: Field Correctness (2 tests)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_04_all_fields_match_request_and_response(
    db_session: AsyncSession,
    test_user: uuid.UUID,
):
    """All fields in UsageLog match the request and response."""
    mock_gateway = MockAdapter(response=make_response(
        model="claude-3-sonnet",
        prompt_tokens=200,
        completion_tokens=150,
    ))
    
    await metered_chat(
        gateway=mock_gateway,
        request=make_request(),
        session=db_session,
        user_id=test_user,
        provider="anthropic",
    )
    await db_session.commit()
    
    result = await db_session.execute(select(UsageLog))
    log = result.scalars().one()
    
    assert log.user_id == test_user
    assert log.provider == "anthropic"
    assert log.model == "claude-3-sonnet"
    assert log.input_tokens == 200
    assert log.output_tokens == 150


@pytest.mark.asyncio
async def test_05_agent_id_is_optional(
    db_session: AsyncSession,
    test_user: uuid.UUID,
):
    """agent_id is optional and can be None."""
    mock_gateway = MockAdapter(response=make_response())
    
    await metered_chat(
        gateway=mock_gateway,
        request=make_request(),
        session=db_session,
        user_id=test_user,
        provider="openai",
        # agent_id not provided
    )
    await db_session.commit()
    
    result = await db_session.execute(select(UsageLog))
    log = result.scalars().one()
    
    assert log.agent_id is None


# ─────────────────────────────────────────────────────────────
# Category 3: Resilience (1 test)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_06_db_write_failure_doesnt_crash_response(
    test_user: uuid.UUID,
):
    """Return the LLM response despite a metering write failure."""
    mock_gateway = MockAdapter(response=make_response(content="Success"))
    mock_session = MagicMock(spec=AsyncSession)
    mock_session.begin_nested.return_value = MagicMock()
    mock_session.add.side_effect = Exception("DB connection lost")
    
    response = await metered_chat(
        gateway=mock_gateway,
        request=make_request(),
        session=mock_session,
        user_id=test_user,
        provider="openai",
    )
    
    # Response should still be returned despite DB failure
    mock_session.add.assert_called_once()
    assert response.content == "Success"


# ─────────────────────────────────────────────────────────────
# Category 4: Integration with Gateway Abstraction (2 tests)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_07_works_with_real_openai_adapter_mocked(
    db_session: AsyncSession,
    test_user: uuid.UUID,
):
    """metered_chat works with the real OpenAIAdapter (mocked client)."""
    with patch("app.llm.openai_adapter.AsyncOpenAI") as MockClient:
        mock_instance = AsyncMock()
        
        # Mock the OpenAI response
        mock_choice = MagicMock()
        mock_choice.message.content = "Hello from OpenAI"
        
        mock_usage = MagicMock()
        mock_usage.prompt_tokens = 300
        mock_usage.completion_tokens = 200
        mock_usage.total_tokens = 500
        
        mock_response = MagicMock()
        mock_response.choices = [mock_choice]
        mock_response.model = "gpt-4"
        mock_response.usage = mock_usage
        
        mock_instance.chat.completions.create.return_value = mock_response
        MockClient.return_value = mock_instance
        
        adapter = OpenAIAdapter(api_key="test-key")
        
        response = await metered_chat(
            gateway=adapter,
            request=make_request(),
            session=db_session,
            user_id=test_user,
            provider="openai",
        )
        await db_session.commit()
        
        # Verify response
        assert response.content == "Hello from OpenAI"
        
        # Verify UsageLog was created
        result = await db_session.execute(select(UsageLog))
        log = result.scalars().one()
        
        assert log.provider == "openai"
        assert log.model == "gpt-4"
        assert log.input_tokens == 300
        assert log.output_tokens == 200


@pytest.mark.asyncio
async def test_08_works_with_router_mocked(
    db_session: AsyncSession,
    test_user: uuid.UUID,
):
    """metered_chat works with the Router (proves abstraction)."""
    primary = MockAdapter(response=make_response(
        content="from primary",
        model="gpt-4",
        prompt_tokens=150,
        completion_tokens=100,
    ))
    fallback = MockAdapter(response=make_response(content="from fallback"))
    
    router = Router(primary=primary, fallback=fallback)
    
    response = await metered_chat(
        gateway=router,
        request=make_request(),
        session=db_session,
        user_id=test_user,
        provider="openai",
    )
    await db_session.commit()
    
    # Verify response came from primary
    assert response.content == "from primary"
    
    # Verify UsageLog was created
    result = await db_session.execute(select(UsageLog))
    log = result.scalars().one()
    
    assert log.model == "gpt-4"
    assert log.input_tokens == 150
    assert log.output_tokens == 100

@pytest.mark.asyncio
async def test_09_insert_failure_preserves_session(
    db_session: AsyncSession,
    test_user: uuid.UUID,
):
    gateway = MockAdapter(
        response=make_response(content="Success")
    )

    response = await metered_chat(
        gateway=gateway,
        request=make_request(),
        session=db_session,
        user_id=test_user,
        provider="x" * 51,
    )

    assert response.content == "Success"

    await db_session.commit()

    result = await db_session.execute(select(UsageLog))
    assert result.scalars().all() == []@pytest.mark.asyncio
async def test_09_insert_failure_preserves_session(
    db_session: AsyncSession,
    test_user: uuid.UUID,
):
    gateway = MockAdapter(
        response=make_response(content="Success")
    )

    response = await metered_chat(
        gateway=gateway,
        request=make_request(),
        session=db_session,
        user_id=test_user,
        provider="x" * 51,
    )

    assert response.content == "Success"

    await db_session.commit()

    result = await db_session.execute(select(UsageLog))
    assert result.scalars().all() == []


@pytest.mark.asyncio
async def test_10_fallback_provider_attribution(
    db_session: AsyncSession,
    test_user: uuid.UUID,
):
    from app.llm.models import RateLimitError

    primary = AsyncMock()
    primary.chat.side_effect = RateLimitError("Rate limited")

    fallback = MockAdapter(
        response=LLMResponse(
            content="Fallback success",
            model="claude-3-sonnet",
            provider="anthropic",
            usage=Usage(
                prompt_tokens=1000,
                completion_tokens=1000,
                total_tokens=2000,
            ),
        )
    )

    router = Router(
        primary=primary,
        fallback=fallback,
        fallback_model="claude-3-sonnet",
    )

    response = await metered_chat(
        gateway=router,
        request=make_request(),
        session=db_session,
        user_id=test_user,
        provider="openai",
    )

    await db_session.commit()

    result = await db_session.execute(select(UsageLog))
    log = result.scalars().one()

    assert response.content == "Fallback success"
    assert log.provider == "anthropic"
    assert log.model == "claude-3-sonnet"
    assert float(log.cost_usd) == pytest.approx(0.018)




@pytest.mark.asyncio
async def test_11_preserves_six_decimal_cost(
    db_session: AsyncSession,
    test_user: uuid.UUID,
):
    from decimal import Decimal

    gateway = MockAdapter(
        response=make_response(
            model="claude-haiku-5-5",
            prompt_tokens=10,
            completion_tokens=5,
        )
    )

    await metered_chat(
        gateway=gateway,
        request=make_request(),
        session=db_session,
        user_id=test_user,
        provider="anthropic",
    )

    await db_session.commit()

    result = await db_session.execute(
        select(UsageLog).where(
            UsageLog.user_id == test_user
        )
    )

    log = result.scalars().one()

    assert log.cost_usd == Decimal("0.000004")
    assert log.input_tokens == 10
    assert log.output_tokens == 5
