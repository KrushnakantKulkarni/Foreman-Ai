import asyncio
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.core import redis_client
from app.core.redis_client import RedisUnavailable, redis_command


@pytest.fixture
def transport(monkeypatch):
    settings = redis_client.settings

    monkeypatch.setattr(
        settings,
        "upstash_redis_rest_url",
        "https://redis.example.test",
    )
    monkeypatch.setattr(
        settings,
        "upstash_redis_rest_token",
        "test-private-token",
    )
    monkeypatch.setattr(
        settings,
        "redis_timeout_seconds",
        0.1,
    )

    client = AsyncMock()
    context = AsyncMock()
    context.__aenter__.return_value = client

    factory = Mock(return_value=context)

    monkeypatch.setattr(
        redis_client.httpx,
        "AsyncClient",
        factory,
    )

    return client, factory


async def test_successful_redis_command(transport):
    client, factory = transport

    client.post.return_value = httpx.Response(
        200,
        json={"result": "PONG"},
        request=httpx.Request(
            "POST", "https://redis.example.test"
        ),
    )

    assert await redis_command("PING") == "PONG"

    factory.assert_called_once_with(
        timeout=0.1,
        follow_redirects=False,
        trust_env=False,
    )

    client.post.assert_awaited_once_with(
        "https://redis.example.test",
        headers={
            "Authorization": "Bearer test-private-token"
        },
        json=["PING"],
    )


@pytest.mark.parametrize(
    "status,payload",
    [
        (401, {"error": "Unauthorized"}),
        (429, {"error": "Quota exceeded"}),
        (500, {"error": "Server failure"}),
        (302, {}),
        (200, {"error": "Private Redis error"}),
        (200, {}),
        (200, []),
    ],
)
async def test_invalid_redis_response(
    transport, status, payload
):
    client, _ = transport

    client.post.return_value = httpx.Response(
        status,
        json=payload,
        request=httpx.Request(
            "POST", "https://redis.example.test"
        ),
    )

    with pytest.raises(RedisUnavailable) as captured:
        await redis_command("PING")

    assert str(captured.value) == "Redis operation failed"


@pytest.mark.parametrize(
    "url",
    [
        "http://redis.example.test",
        "https://user:password@redis.example.test",
        "https://redis.example.test?token=private",
        "https://redis.example.test/private",
    ],
)
async def test_invalid_redis_endpoint(
    transport, monkeypatch, url
):
    _, factory = transport

    monkeypatch.setattr(
        redis_client.settings,
        "upstash_redis_rest_url",
        url,
    )

    with pytest.raises(RedisUnavailable):
        await redis_command("PING")

    factory.assert_not_called()


async def test_missing_redis_credentials(
    transport, monkeypatch
):
    _, factory = transport

    monkeypatch.setattr(
        redis_client.settings,
        "upstash_redis_rest_token",
        None,
    )

    with pytest.raises(RedisUnavailable):
        await redis_command("PING")

    factory.assert_not_called()


async def test_total_redis_deadline(transport):
    client, _ = transport

    async def slow_request(*args, **kwargs):
        await asyncio.sleep(10)

    client.post.side_effect = slow_request

    with pytest.raises(RedisUnavailable):
        await asyncio.wait_for(
            redis_command("PING"),
            timeout=1,
        )


async def test_transport_error_sanitized(transport):
    client, _ = transport

    client.post.side_effect = httpx.ConnectError(
        "PRIVATE_TRANSPORT_DETAILS"
    )

    with pytest.raises(RedisUnavailable) as captured:
        await redis_command("PING")

    assert str(captured.value) == "Redis operation failed"


async def test_cancellation_propagates(transport):
    client, _ = transport

    client.post.side_effect = asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await redis_command("PING")
