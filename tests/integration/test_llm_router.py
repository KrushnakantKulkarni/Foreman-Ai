"""
Integration tests for the LLM Router with primary/fallback failover.

These tests prove that the router:
1. Returns the primary response on success
2. Falls back on retryable errors (RateLimitError, TimeoutError)
3. Does NOT fall back on non-retryable errors (AuthenticationError, generic LLMError)
4. Propagates the fallback's error when both fail
5. Satisfies the LLMGateway Protocol (composability)

Categories:
1. Happy Path (2 tests)
2. Retryable Errors Trigger Fallback (4 tests)
3. Non-Retryable Errors Skip Fallback (4 tests)
4. Both Fail (3 tests)
5. Request Passthrough (2 tests)

Total: 15 tests
"""

import pytest

from app.llm.router import Router
from app.llm.gateway import LLMGateway
from app.llm.models import (
    LLMRequest,
    LLMResponse,
    Message,
    Usage,
    RateLimitError,
    TimeoutError,
    AuthenticationError,
    LLMError,
)


# ─────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────

class MockAdapter:
    """
    A minimal LLMGateway implementation for testing.
    
    Can be configured to either return a response or raise an error.
    Tracks call_count and last_request for assertions.
    """

    def __init__(
        self,
        response: LLMResponse | None = None,
        error: Exception | None = None,
    ) -> None:
        self._response = response
        self._error = error
        self.call_count = 0
        self.last_request: LLMRequest | None = None

    async def chat(self, request: LLMRequest) -> LLMResponse:
        self.call_count += 1
        self.last_request = request
        if self._error is not None:
            raise self._error
        assert self._response is not None
        return self._response


def make_response(content: str = "Hello", model: str = "gpt-4") -> LLMResponse:
    """Build a standard LLMResponse for testing."""
    return LLMResponse(
        content=content,
        model=model,
        usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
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
# Category 1: Happy Path (2 tests)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_01_primary_succeeds_returns_primary_response():
    """When primary succeeds, router returns primary's response."""
    primary = MockAdapter(response=make_response(content="from primary"))
    fallback = MockAdapter(response=make_response(content="from fallback"))
    router = Router(primary=primary, fallback=fallback)

    response = await router.chat(make_request())

    assert response.content == "from primary"
    assert primary.call_count == 1
    assert fallback.call_count == 0  # fallback not called


@pytest.mark.asyncio
async def test_02_router_satisfies_llm_gateway_protocol():
    """Router satisfies the LLMGateway Protocol (composability)."""
    primary = MockAdapter(response=make_response())
    fallback = MockAdapter(response=make_response())
    router = Router(primary=primary, fallback=fallback)

    assert isinstance(router, LLMGateway)


# ─────────────────────────────────────────────────────────────
# Category 2: Retryable Errors Trigger Fallback (4 tests)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_03_primary_rate_limit_triggers_fallback():
    """Primary RateLimitError → router tries fallback."""
    primary = MockAdapter(error=RateLimitError("rate limited"))
    fallback = MockAdapter(response=make_response(content="from fallback"))
    router = Router(primary=primary, fallback=fallback)

    response = await router.chat(make_request())

    assert response.content == "from fallback"
    assert primary.call_count == 1
    assert fallback.call_count == 1


@pytest.mark.asyncio
async def test_04_primary_timeout_triggers_fallback():
    """Primary TimeoutError → router tries fallback."""
    primary = MockAdapter(error=TimeoutError("timed out"))
    fallback = MockAdapter(response=make_response(content="from fallback"))
    router = Router(primary=primary, fallback=fallback)

    response = await router.chat(make_request())

    assert response.content == "from fallback"
    assert primary.call_count == 1
    assert fallback.call_count == 1


@pytest.mark.asyncio
async def test_05_fallback_response_is_returned():
    """When fallback succeeds, its response (with its model/usage) is returned."""
    fallback_response = make_response(content="fallback content", model="claude-3")
    primary = MockAdapter(error=RateLimitError("rate limited"))
    fallback = MockAdapter(response=fallback_response)
    router = Router(primary=primary, fallback=fallback)

    response = await router.chat(make_request())

    assert response.content == "fallback content"
    assert response.model == "claude-3"
    assert response.usage.total_tokens == 15


@pytest.mark.asyncio
async def test_06_fallback_called_exactly_once():
    """Fallback is called exactly once, not multiple times."""
    primary = MockAdapter(error=RateLimitError("rate limited"))
    fallback = MockAdapter(response=make_response())
    router = Router(primary=primary, fallback=fallback)

    await router.chat(make_request())

    assert fallback.call_count == 1  # exactly once, no infinite retry


# ─────────────────────────────────────────────────────────────
# Category 3: Non-Retryable Errors Skip Fallback (4 tests)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_07_primary_auth_error_skips_fallback():
    """Primary AuthenticationError → fallback NOT called, error propagates."""
    primary = MockAdapter(error=AuthenticationError("invalid key"))
    fallback = MockAdapter(response=make_response())
    router = Router(primary=primary, fallback=fallback)

    with pytest.raises(AuthenticationError) as exc_info:
        await router.chat(make_request())

    assert "invalid key" in str(exc_info.value)
    assert primary.call_count == 1
    assert fallback.call_count == 0  # fallback NOT called


@pytest.mark.asyncio
async def test_08_primary_generic_error_skips_fallback():
    """Primary generic LLMError → fallback NOT called, error propagates."""
    primary = MockAdapter(error=LLMError("unknown error"))
    fallback = MockAdapter(response=make_response())
    router = Router(primary=primary, fallback=fallback)

    with pytest.raises(LLMError) as exc_info:
        await router.chat(make_request())

    assert "unknown error" in str(exc_info.value)
    assert primary.call_count == 1
    assert fallback.call_count == 0  # fallback NOT called


@pytest.mark.asyncio
async def test_09_auth_error_message_preserved():
    """AuthenticationError message from primary is preserved."""
    primary = MockAdapter(error=AuthenticationError("bad credentials"))
    fallback = MockAdapter(response=make_response())
    router = Router(primary=primary, fallback=fallback)

    with pytest.raises(AuthenticationError) as exc_info:
        await router.chat(make_request())

    assert "bad credentials" in str(exc_info.value)


@pytest.mark.asyncio
async def test_10_generic_error_message_preserved():
    """Generic LLMError message from primary is preserved."""
    primary = MockAdapter(error=LLMError("server unavailable"))
    fallback = MockAdapter(response=make_response())
    router = Router(primary=primary, fallback=fallback)

    with pytest.raises(LLMError) as exc_info:
        await router.chat(make_request())

    assert "server unavailable" in str(exc_info.value)


# ─────────────────────────────────────────────────────────────
# Category 4: Both Fail (3 tests)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_11_both_fail_fallback_error_propagates():
    """When both fail, fallback's error propagates (most recent failure)."""
    primary = MockAdapter(error=RateLimitError("primary rate limited"))
    fallback = MockAdapter(error=TimeoutError("fallback timed out"))
    router = Router(primary=primary, fallback=fallback)

    with pytest.raises(TimeoutError) as exc_info:
        await router.chat(make_request())

    # Fallback's error propagates, not primary's
    assert "fallback timed out" in str(exc_info.value)
    assert primary.call_count == 1
    assert fallback.call_count == 1


@pytest.mark.asyncio
async def test_12_fallback_rate_limit_propagates():
    """When fallback also hits rate limit, that error propagates."""
    primary = MockAdapter(error=RateLimitError("primary rate limited"))
    fallback = MockAdapter(error=RateLimitError("fallback rate limited"))
    router = Router(primary=primary, fallback=fallback)

    with pytest.raises(RateLimitError) as exc_info:
        await router.chat(make_request())

    assert "fallback rate limited" in str(exc_info.value)


@pytest.mark.asyncio
async def test_13_fallback_timeout_propagates():
    """When fallback also times out, that error propagates."""
    primary = MockAdapter(error=TimeoutError("primary timed out"))
    fallback = MockAdapter(error=TimeoutError("fallback timed out"))
    router = Router(primary=primary, fallback=fallback)

    with pytest.raises(TimeoutError) as exc_info:
        await router.chat(make_request())

    assert "fallback timed out" in str(exc_info.value)


# ─────────────────────────────────────────────────────────────
# Category 5: Request Passthrough (2 tests)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_14_request_passed_unchanged_to_primary():
    """Request is passed unchanged to primary on success."""
    primary = MockAdapter(response=make_response())
    fallback = MockAdapter(response=make_response())
    router = Router(primary=primary, fallback=fallback)

    request = make_request(content="specific question")
    await router.chat(request)

    assert primary.last_request is request  # same object, not a copy


@pytest.mark.asyncio
async def test_15_request_passed_unchanged_to_fallback():
    """Request is passed unchanged to fallback on retryable error."""
    primary = MockAdapter(error=RateLimitError("rate limited"))
    fallback = MockAdapter(response=make_response())
    router = Router(primary=primary, fallback=fallback)

    request = make_request(content="specific question")
    await router.chat(request)

    assert fallback.last_request is request  # same object, not a copy


@pytest.mark.asyncio
async def test_16_fallback_uses_configured_model():
    primary = MockAdapter(error=RateLimitError("rate limited"))
    fallback = MockAdapter(
        response=make_response(model="claude-test")
    )

    router = Router(
        primary=primary,
        fallback=fallback,
        fallback_model="claude-test",
    )

    request = make_request()
    response = await router.chat(request)

    assert primary.last_request is request
    assert fallback.last_request is not request
    assert fallback.last_request == request.model_copy(
        update={"model": "claude-test"}
    )
    assert request.model == "gpt-4"
    assert response.model == "claude-test"
    assert fallback.call_count == 1