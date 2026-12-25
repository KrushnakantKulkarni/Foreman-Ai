import asyncio

import pytest
from fastapi import HTTPException
from pydantic import EmailStr, TypeAdapter
from uuid import uuid4

from app.core.config import settings
from app.core.redis_client import redis_command
from app.core import rate_limiter


def require_local_redis():
    if settings.environment != "local" or not settings.local_redis_url:
        pytest.skip("Dedicated local Redis is not configured")


@pytest.mark.asyncio
async def test_local_native_ping_and_eval():
    require_local_redis()
    assert await redis_command("PING") == "PONG"
    assert await redis_command("EVAL", "return {6,42}", 0) == [6, 42]
    assert await redis_command("EVAL", "return 1", 0) == 1


async def test_local_rate_limit_and_lease_lifecycle(monkeypatch):
    require_local_redis()
    monkeypatch.setattr(rate_limiter, "redis_command", redis_command)
    identity = str(uuid4())
    await rate_limiter.enforce_rate_limit("b001-test", identity, limit=1)
    with pytest.raises(HTTPException) as blocked:
        await rate_limiter.enforce_rate_limit("b001-test", identity, limit=1)
    assert blocked.value.status_code == 429

    key = f"b001-test-lease:{uuid4()}"
    script = rate_limiter.ACQUIRE_LEASE_SCRIPT
    assert await redis_command("EVAL", script, 1, key, "first", 1, 1) == 1
    assert await redis_command("EVAL", script, 1, key, "second", 1, 1) == 0
    assert await redis_command("EVAL", rate_limiter.RELEASE_LEASE_SCRIPT, 1, key, "first") == 1
    assert await redis_command("EVAL", script, 1, key, "third", 1, 1) == 1
    assert await redis_command("EVAL", rate_limiter.RELEASE_LEASE_SCRIPT, 1, key, "third") == 1


async def test_local_lease_expiry_allows_reacquisition():
    require_local_redis()
    key = f"b001-test-expiry:{uuid4()}"
    script = rate_limiter.ACQUIRE_LEASE_SCRIPT
    try:
        assert await redis_command("EVAL", script, 1, key, "first", 1, 1) == 1
        assert await redis_command("EVAL", script, 1, key, "second", 1, 1) == 0
        async with asyncio.timeout(4):
            while await redis_command("EVAL", script, 1, key, "second", 1, 1) == 0:
                await asyncio.sleep(0.05)
    finally:
        await redis_command("EVAL", rate_limiter.RELEASE_LEASE_SCRIPT, 1, key, "first")
        await redis_command("EVAL", rate_limiter.RELEASE_LEASE_SCRIPT, 1, key, "second")


async def test_local_registration_and_login(client, monkeypatch):
    require_local_redis()
    monkeypatch.setattr(rate_limiter, "redis_command", redis_command)
    email = f"b001-{uuid4()}@example.com"
    assert TypeAdapter(EmailStr).validate_python(email) == email
    password = "local-test-password-123"
    registered = await client.post("/auth/register", json={"email": email, "password": password})
    assert registered.status_code == 201
    logged_in = await client.post("/auth/login", json={"email": email, "password": password})
    assert logged_in.status_code == 200
    assert logged_in.json()["token_type"] == "bearer"
