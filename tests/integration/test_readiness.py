from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import OperationalError

import app.main as main
from app.core.redis_client import RedisUnavailable


async def test_health_independent_of_dependencies(client, monkeypatch):
    database = AsyncMock(side_effect=TimeoutError)
    redis = AsyncMock(side_effect=RedisUnavailable)

    monkeypatch.setattr(main, "check_database", database)
    monkeypatch.setattr(main, "redis_command", redis)

    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    database.assert_not_awaited()
    redis.assert_not_awaited()


async def test_ready_when_dependencies_available(client, monkeypatch):
    database = AsyncMock()
    redis = AsyncMock(return_value="PONG")

    monkeypatch.setattr(main, "check_database", database)
    monkeypatch.setattr(main, "redis_command", redis)

    response = await client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready"}
    database.assert_awaited_once()
    redis.assert_awaited_once_with("PING")


@pytest.mark.parametrize(
    "failure",
    ["database", "redis", "timeout", "invalid_pong"],
)
async def test_ready_fails_closed(client, monkeypatch, failure):
    database = AsyncMock()
    redis = AsyncMock(return_value="PONG")

    if failure == "database":
        database.side_effect = OperationalError(
            None, None, Exception("private database error")
        )
    elif failure == "redis":
        redis.side_effect = RedisUnavailable("private redis error")
    elif failure == "timeout":
        database.side_effect = TimeoutError
    else:
        redis.return_value = "INVALID"

    monkeypatch.setattr(main, "check_database", database)
    monkeypatch.setattr(main, "redis_command", redis)

    response = await client.get("/ready")

    assert response.status_code == 503
    assert response.json()["code"] == "dependencies_unavailable"
    assert "private" not in response.text


@pytest.mark.parametrize("failure", ["admission", "coordination"])
async def test_readiness_rechecks_after_suspended_probe(client, monkeypatch, failure):
    import asyncio
    from app.documents.ingestion import resource_admission_blocked
    entered, release = asyncio.Event(), asyncio.Event()
    async def probe():
        entered.set()
        await release.wait()
    monkeypatch.setattr(main, "check_database", probe)
    task = asyncio.create_task(client.get("/ready"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if failure == "admission":
            resource_admission_blocked.set()
        else:
            main.app.state.maintenance_lock._lost = True
        release.set()
        assert (await asyncio.wait_for(task, 3)).status_code == 503
        assert (await client.get("/health")).status_code == 200
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
