from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.core import demo_intake
from app.core.redis_client import RedisUnavailable


async def test_one_eval_and_isolated_keys(monkeypatch):
    command = AsyncMock(return_value=[1, 0])
    monkeypatch.setattr(demo_intake, "redis_command", command)
    await demo_intake.admit_public_demo("192.0.2.1")
    command.assert_awaited_once_with("EVAL", demo_intake.ADMISSION_SCRIPT, 3,
                                     *demo_intake.admission_keys("192.0.2.1"))
    first = demo_intake.admission_keys("192.0.2.1")
    second = demo_intake.admission_keys("192.0.2.2")
    assert first[0] != second[0] and first[1:] == second[1:]
    assert all("b010-public" in key and ":limit:" not in key and "192.0.2.1" not in key for key in first)
    assert len({key.split("{")[1].split("}")[0] for key in first}) == 1


@pytest.mark.parametrize("retry", [1, 60, 3600, 86400])
async def test_throttled(monkeypatch, retry):
    command = AsyncMock(return_value=[0, retry])
    monkeypatch.setattr(demo_intake, "redis_command", command)
    with pytest.raises(HTTPException) as error:
        await demo_intake.admit_public_demo("192.0.2.1")
    assert error.value.status_code == 429
    assert error.value.headers == {"Retry-After": str(retry)}
    command.assert_awaited_once()


@pytest.mark.parametrize("result", [None, {}, (), [], [1], [1, 0, 0], [True, 0],
    [1, False], ["1", 0], [1, 1], [0, 0], [0, -1], [0, 86401], [-1, 0], [2, 0], [0, 1.5]])
async def test_invalid_result(monkeypatch, result):
    command = AsyncMock(return_value=result)
    monkeypatch.setattr(demo_intake, "redis_command", command)
    with pytest.raises(HTTPException) as error:
        await demo_intake.admit_public_demo("192.0.2.1")
    assert error.value.status_code == 503
    command.assert_awaited_once()


@pytest.mark.parametrize("failure", [RedisUnavailable("PRIVATE"), RuntimeError("PRIVATE"), TimeoutError("PRIVATE")])
async def test_transport_failure_no_retry(monkeypatch, failure):
    command = AsyncMock(side_effect=failure)
    monkeypatch.setattr(demo_intake, "redis_command", command)
    with pytest.raises(HTTPException) as error:
        await demo_intake.admit_public_demo("192.0.2.1")
    assert error.value.status_code == 503
    assert "PRIVATE" not in str(error.value)
    command.assert_awaited_once()
