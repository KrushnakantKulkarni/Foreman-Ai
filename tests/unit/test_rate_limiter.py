from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.core import rate_limiter
from app.core.redis_client import RedisUnavailable


async def test_rate_limit_allows_request(monkeypatch):
    command = AsyncMock(return_value=[1, 60])
    monkeypatch.setattr(rate_limiter, "redis_command", command)

    await rate_limiter.enforce_rate_limit(
        "login", "192.0.2.1", limit=5
    )

    command.assert_awaited_once_with(
        "EVAL",
        rate_limiter.RATE_LIMIT_SCRIPT,
        1,
        rate_limiter.limiter_key("login", "192.0.2.1"),
        60,
    )


async def test_rate_limit_rejects_excess(monkeypatch):
    command = AsyncMock(return_value=[6, 42])
    monkeypatch.setattr(rate_limiter, "redis_command", command)

    with pytest.raises(HTTPException) as captured:
        await rate_limiter.enforce_rate_limit(
            "login", "192.0.2.1", limit=5
        )

    assert captured.value.status_code == 429
    assert captured.value.detail == {
        "code": "rate_limit_exceeded"
    }
    assert captured.value.headers["Retry-After"] == "42"


async def test_redis_failure_is_fail_closed(monkeypatch):
    command = AsyncMock(
        side_effect=RedisUnavailable("PRIVATE_MARKER")
    )
    monkeypatch.setattr(rate_limiter, "redis_command", command)

    with pytest.raises(HTTPException) as captured:
        await rate_limiter.enforce_rate_limit(
            "invoke", "user-1", limit=10
        )

    assert captured.value.status_code == 503
    assert captured.value.detail == {
        "code": "limiter_unavailable"
    }
    assert "PRIVATE_MARKER" not in str(captured.value.detail)


@pytest.mark.parametrize(
    "result",
    [None, {}, [], [1], ["1", 60], [True, 60], [1, -1], [0, 60], [1, 61]],
)
async def test_invalid_redis_response_fails_closed(
    monkeypatch, result
):
    monkeypatch.setattr(
        rate_limiter,
        "redis_command",
        AsyncMock(return_value=result),
    )

    with pytest.raises(HTTPException) as captured:
        await rate_limiter.enforce_rate_limit(
            "register", "192.0.2.1", limit=3
        )

    assert captured.value.status_code == 503
    assert captured.value.detail["code"] == "limiter_unavailable"


def test_limiter_key_isolation():
    first = rate_limiter.limiter_key("login", "192.0.2.1")
    second = rate_limiter.limiter_key("login", "192.0.2.2")
    third = rate_limiter.limiter_key("register", "192.0.2.1")

    assert len({first, second, third}) == 3
    assert "192.0.2.1" not in first
