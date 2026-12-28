import asyncio
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException

from app.core import redis_client
from app.core.config import Settings
from app.core.redis_client import RedisCleanupUnconfirmed, RedisUnavailable, redis_command
from app.documents.ingestion import ResourceCleanupUnconfirmed, resource_admission_blocked


@pytest.fixture
def transport(monkeypatch):
    settings = redis_client.settings

    monkeypatch.setattr(settings, "local_redis_url", None)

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
    factory = Mock(return_value=client)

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
    client.aclose.assert_awaited_once()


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


@pytest.fixture
def native_transport(monkeypatch):
    monkeypatch.setattr(redis_client.settings, "environment", "local")
    monkeypatch.setattr(redis_client.settings, "local_redis_url", "redis://127.0.0.1:6379")
    monkeypatch.setattr(redis_client.settings, "upstash_redis_rest_url", None)
    monkeypatch.setattr(redis_client.settings, "upstash_redis_rest_token", None)
    monkeypatch.setattr(redis_client.settings, "redis_timeout_seconds", 0.1)
    client = AsyncMock()
    factory = Mock(return_value=client)
    monkeypatch.setattr(redis_client.redis_async.Redis, "from_url", factory)
    return client, factory


async def test_native_ping_and_cleanup(native_transport):
    client, factory = native_transport
    client.execute_command.return_value = True
    assert await redis_command("PING") == "PONG"
    client.execute_command.assert_awaited_once_with("PING")
    client.aclose.assert_awaited_once()
    kwargs = factory.call_args.kwargs
    assert factory.call_args.args == ("redis://127.0.0.1:6379",)
    assert kwargs["retry_on_timeout"] is False
    assert kwargs["retry"].get_retries() == 0


async def test_native_eval_preserves_types(native_transport):
    client, _ = native_transport
    client.execute_command.return_value = [6, 42]
    assert await redis_command("EVAL", "return {6,42}", 0) == [6, 42]
    client.execute_command.return_value = 1
    assert await redis_command("EVAL", "return 1", 0) == 1
    assert client.aclose.await_count == 2


async def test_native_error_is_sanitized_and_closed(native_transport):
    client, _ = native_transport
    client.execute_command.side_effect = redis_client.RedisError("PRIVATE_MARKER")
    with pytest.raises(RedisUnavailable, match="Redis operation failed") as captured:
        await redis_command("PING")
    assert "PRIVATE_MARKER" not in str(captured.value)
    client.aclose.assert_awaited_once()


async def test_native_cleanup_error_is_sanitized(native_transport):
    client, _ = native_transport
    client.execute_command.return_value = True
    client.aclose.side_effect = redis_client.RedisError("PRIVATE_CLOSE_DETAILS")
    with pytest.raises(RedisCleanupUnconfirmed, match="Redis operation failed") as captured:
        await redis_command("PING")
    assert "PRIVATE_CLOSE_DETAILS" not in str(captured.value)
    assert resource_admission_blocked.is_set()


@pytest.mark.parametrize("cleanup_error", [
    redis_client.RedisError("PRIVATE_CLOSE_DETAILS"),
    TimeoutError("PRIVATE_TIMEOUT_DETAILS"),
])
async def test_native_cancellation_survives_cleanup_failure(native_transport, cleanup_error):
    client, _ = native_transport
    client.execute_command.side_effect = asyncio.CancelledError()
    client.aclose.side_effect = cleanup_error
    with pytest.raises(asyncio.CancelledError):
        await redis_command("PING")
    client.aclose.assert_awaited_once()
    assert resource_admission_blocked.is_set()


@pytest.mark.parametrize("fixture_name", ["native_transport", "transport"])
@pytest.mark.parametrize("close_fails", [True, False])
async def test_repeated_cancellation_waits_for_redis_cleanup(request, fixture_name, close_fails):
    client, _ = request.getfixturevalue(fixture_name)
    client.execute_command.return_value = True
    client.post.return_value = httpx.Response(200, json={"result": "PONG"},
                                              request=httpx.Request("POST", "https://redis.example.test"))
    entered, release = asyncio.Event(), asyncio.Event()

    async def close():
        entered.set()
        await release.wait()
        if close_fails:
            raise OSError("PRIVATE_CLOSE_DETAILS")

    client.aclose.side_effect = close
    task = asyncio.create_task(redis_command("PING"))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert resource_admission_blocked.is_set() is close_fails


async def test_native_unconfirmed_cleanup_blocks_new_invocation(native_transport, monkeypatch):
    from app.core import rate_limiter

    client, _ = native_transport
    client.execute_command.return_value = 1
    client.aclose.side_effect = asyncio.CancelledError()
    monkeypatch.setattr(rate_limiter, "redis_command", redis_command)
    with pytest.raises(HTTPException) as captured:
        async with rate_limiter.invoke_concurrency("first-user"):
            pytest.fail("lease admission ignored Redis closure failure")
    assert captured.value.detail == {"code": "limiter_unavailable"}
    assert resource_admission_blocked.is_set()
    with pytest.raises(ResourceCleanupUnconfirmed):
        async with rate_limiter.invoke_concurrency("second-user"):
            pytest.fail("cleanup latch did not block an unrelated invocation")
    client.execute_command.assert_awaited_once()


async def test_http_primary_failure_survives_close_failure(transport):
    client, _ = transport
    client.post.side_effect = httpx.ConnectError("private transport failure")
    client.aclose.side_effect = OSError("private close failure")
    with pytest.raises(RedisUnavailable, match="Redis operation failed") as captured:
        await redis_command("PING")
    assert type(captured.value) is RedisUnavailable
    assert resource_admission_blocked.is_set()


async def test_native_timeout_is_bounded(native_transport):
    client, _ = native_transport
    async def slow(*args):
        await asyncio.sleep(1)
    client.execute_command.side_effect = slow
    with pytest.raises(RedisUnavailable):
        await redis_command("PING")
    client.aclose.assert_awaited_once()


@pytest.mark.parametrize("url", [
    "redis://example.com:6379", "rediss://localhost:6379",
    "redis://localhost:6380", "redis://user:secret@localhost:6379",
    "redis://localhost:6379/1", "redis://localhost:6379?x=1",
])
async def test_native_rejects_unapproved_endpoint(native_transport, monkeypatch, url):
    _, factory = native_transport
    monkeypatch.setattr(redis_client.settings, "local_redis_url", url)
    with pytest.raises(RedisUnavailable):
        await redis_command("PING")
    factory.assert_not_called()


async def test_native_rejects_ambiguous_and_nonlocal(native_transport, monkeypatch):
    _, factory = native_transport
    monkeypatch.setattr(redis_client.settings, "upstash_redis_rest_token", "secret")
    with pytest.raises(RedisUnavailable):
        await redis_command("PING")
    monkeypatch.setattr(redis_client.settings, "upstash_redis_rest_token", None)
    monkeypatch.setattr(redis_client.settings, "environment", "prod")
    with pytest.raises(RedisUnavailable):
        await redis_command("PING")
    factory.assert_not_called()


def test_native_settings_reject_ambiguous_and_nonlocal(monkeypatch):
    for name in ("LOCAL_REDIS_URL", "UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    base = {"SECRET_KEY": "test-only", "local_redis_url": "redis://localhost:6379"}
    assert Settings(_env_file=None, **base).local_redis_url == base["local_redis_url"]
    with pytest.raises(ValueError):
        Settings(_env_file=None, environment="staging", **base)
    with pytest.raises(ValueError):
        Settings(_env_file=None, upstash_redis_rest_url="https://redis.example.test", **base)
    with pytest.raises(ValueError) as captured:
        Settings(_env_file=None, upstash_redis_rest_token="PRIVATE_MARKER", **base)
    assert "PRIVATE_MARKER" not in str(captured.value)
    with pytest.raises(ValueError) as captured:
        Settings(_env_file=None, local_redis_url="redis://user:PRIVATE_URL_SECRET@localhost:6379", SECRET_KEY="PRIVATE_KEY_SECRET")
    assert "PRIVATE_URL_SECRET" not in str(captured.value)
    assert "PRIVATE_KEY_SECRET" not in str(captured.value)
