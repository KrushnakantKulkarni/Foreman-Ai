from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.core import rate_limiter
from app.core.redis_client import RedisUnavailable


async def test_acquire_and_release(monkeypatch):
    command = AsyncMock(side_effect=[1, 1])
    monkeypatch.setattr(rate_limiter, "redis_command", command)

    async with rate_limiter.invoke_concurrency("user-1"):
        assert command.await_count == 1

    assert command.await_count == 2

    acquire = command.await_args_list[0].args
    release = command.await_args_list[1].args

    assert acquire[1] == rate_limiter.ACQUIRE_LEASE_SCRIPT
    assert release[1] == rate_limiter.RELEASE_LEASE_SCRIPT

    assert acquire[3] == release[3]
    assert acquire[4] == release[4]


async def test_concurrency_limit_rejected(monkeypatch):
    command = AsyncMock(return_value=0)
    monkeypatch.setattr(rate_limiter, "redis_command", command)

    with pytest.raises(HTTPException) as captured:
        async with rate_limiter.invoke_concurrency("user-1"):
            pytest.fail("Execution must not start")

    assert captured.value.status_code == 429
    assert captured.value.detail["code"] == (
        "concurrency_limit_exceeded"
    )
    command.assert_awaited_once()


async def test_concurrency_redis_failure(monkeypatch):
    command = AsyncMock(side_effect=RedisUnavailable())
    monkeypatch.setattr(rate_limiter, "redis_command", command)

    with pytest.raises(HTTPException) as captured:
        async with rate_limiter.invoke_concurrency("user-1"):
            pytest.fail("Execution must not start")

    assert captured.value.status_code == 503
    assert captured.value.detail["code"] == "limiter_unavailable"


async def test_release_after_execution_failure(monkeypatch):
    command = AsyncMock(side_effect=[1, 1])
    monkeypatch.setattr(rate_limiter, "redis_command", command)

    with pytest.raises(RuntimeError, match="execution failed"):
        async with rate_limiter.invoke_concurrency("user-1"):
            raise RuntimeError("execution failed")

    assert command.await_count == 2


async def test_release_failure_preserves_result(monkeypatch):
    command = AsyncMock(
        side_effect=[1, RedisUnavailable()]
    )
    monkeypatch.setattr(rate_limiter, "redis_command", command)

    async with rate_limiter.invoke_concurrency("user-1"):
        result = "completed"

    assert result == "completed"
    assert command.await_count == 2


async def test_invoke_timeout_releases_lease(monkeypatch):
    import asyncio

    command = AsyncMock(side_effect=[1, 1])
    monkeypatch.setattr(rate_limiter, "redis_command", command)
    monkeypatch.setattr(
        rate_limiter, "INVOKE_TIMEOUT_SECONDS", 0.01
    )

    with pytest.raises(HTTPException) as captured:
        async with rate_limiter.invoke_concurrency("user-1"):
            await asyncio.sleep(1)

    assert captured.value.status_code == 504
    assert captured.value.detail["code"] == "invoke_timeout"
    assert command.await_count == 2


async def test_cancelled_invoke_releases_lease(monkeypatch):
    import asyncio

    command = AsyncMock(side_effect=[1, 1])
    monkeypatch.setattr(rate_limiter, "redis_command", command)

    with pytest.raises(asyncio.CancelledError):
        async with rate_limiter.invoke_concurrency("user-1"):
            raise asyncio.CancelledError()

    assert command.await_count == 2


async def test_unconfirmed_cleanup_retains_lease(monkeypatch):
    from unittest.mock import Mock
    from app.core.budget import BudgetCleanupUnconfirmed

    command = AsyncMock(side_effect=[1, 1])
    warning = Mock()
    monkeypatch.setattr(rate_limiter, "redis_command", command)
    monkeypatch.setattr(rate_limiter.logger, "warning", warning)

    with pytest.raises(BudgetCleanupUnconfirmed):
        async with rate_limiter.invoke_concurrency("user-1"):
            raise BudgetCleanupUnconfirmed()

    command.assert_awaited_once()
    assert command.await_args.args[1] == rate_limiter.ACQUIRE_LEASE_SCRIPT
    warning.assert_called_once_with("invoke_lease_retained_unconfirmed_cleanup")


async def test_ordinary_financial_uncertainty_releases_lease(monkeypatch):
    from app.core.budget import BudgetError

    command = AsyncMock(side_effect=[1, 1])
    monkeypatch.setattr(rate_limiter, "redis_command", command)

    with pytest.raises(BudgetError, match="budget_reservation_uncertain"):
        async with rate_limiter.invoke_concurrency("user-1"):
            raise BudgetError("budget_reservation_uncertain")

    assert command.await_count == 2
    assert command.await_args_list[1].args[1] == rate_limiter.RELEASE_LEASE_SCRIPT
