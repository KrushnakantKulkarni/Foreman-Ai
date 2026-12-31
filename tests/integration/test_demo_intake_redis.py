"""Run only with explicitly prepared disposable local Redis.

Test-only script substitution exercises UTC boundaries deterministically; the
production helper has no clock argument. Cleanup deletes only this test's keys.
"""
import asyncio
import os
from hashlib import sha256
from uuid import uuid4

import pytest

from app.core.config import settings
from app.core.demo_intake import ADMISSION_SCRIPT
from app.core.redis_client import redis_command


@pytest.fixture
async def redis_case():
    if os.environ.get("B010_DISPOSABLE_REDIS") != "1":
        pytest.skip("Disposable local Redis has not been explicitly prepared")
    assert settings.environment == "local" and settings.local_redis_url
    assert not settings.upstash_redis_rest_url and not settings.upstash_redis_rest_token
    assert await redis_command("PING") == "PONG"
    prefix = f"foreman:{{b010-test-{uuid4().hex}}}:"
    used = set()

    def keys(client):
        result = (prefix + sha256(client.encode()).hexdigest(), prefix + "hour", prefix + "day")
        used.update(result)
        return result

    async def attempt(client, now=None):
        script = ADMISSION_SCRIPT
        if now is not None:
            script = script.replace("local now = tonumber(redis.call('TIME')[1])", f"local now = {now}")
        return await redis_command("EVAL", script, 3, *keys(client))

    yield keys, attempt
    if used:
        await redis_command("DEL", *used)


async def test_real_time_concurrent_same_client(redis_case):
    keys, attempt = redis_case
    # Avoid crossing an actual minute boundary during the concurrency assertion.
    now = int((await redis_command("TIME"))[0])
    if now % 60 > 50:
        pytest.skip("Too close to actual minute rollover; rerun in the next minute")
    results = await asyncio.gather(*(attempt("192.0.2.1") for _ in range(15)))
    assert sum(result == [1, 0] for result in results) == 3
    assert all(result[0] in (0, 1) for result in results)
    for key, maximum in zip(keys("192.0.2.1"), (60, 3600, 86400)):
        assert 0 <= await redis_command("TTL", key) <= maximum


async def test_thirty_clients_hour_and_day_caps(redis_case):
    keys, attempt = redis_case
    now = 8640000
    results = await asyncio.gather(*(attempt(str(i), now) for i in range(30)))
    assert all(result == [1, 0] for result in results)
    results = await asyncio.gather(*(attempt(str(i), now) for i in range(30, 80)))
    assert sum(result == [1, 0] for result in results) == 30
    assert all(result == [0, 3600] for result in results if result[0] == 0)
    assert await redis_command("GET", keys("never-admitted")[0]) is None
    results = await asyncio.gather(*(attempt(str(i), now + 3600) for i in range(80, 140)))
    assert sum(result == [1, 0] for result in results) == 40
    assert all(result == [0, 82800] for result in results if result[0] == 0)


@pytest.mark.parametrize("duration", [60, 3600, 86400])
async def test_utc_rollover_and_no_partial_consumption(redis_case, duration):
    keys, attempt = redis_case
    now = 8640000
    durations = (60, 3600, 86400)
    limits = (3, 60, 100)
    selected = durations.index(duration)
    bucket_keys = keys("client")
    for key, seconds, limit in zip(bucket_keys, durations, limits):
        await redis_command("SET", key, f"{now}:{limit if seconds == duration else 1}", "EX", seconds)
    before = [await redis_command("GET", key) for key in bucket_keys]
    assert await attempt("client", now + duration - 1) == [0, 1]
    assert [await redis_command("GET", key) for key in bucket_keys] == before
    assert await attempt("client", now + duration) == [1, 0]
    assert (await redis_command("GET", bucket_keys[selected])).decode() == f"{now + duration}:1"


@pytest.mark.parametrize("raw", ["bad", "0:-1", "8640000:0", "8640000:4", "8640060:1", "08640000:1"])
async def test_corrupt_state_no_writes(redis_case, raw):
    keys, attempt = redis_case
    bucket_keys = keys("client")
    await redis_command("SET", bucket_keys[0], raw, "EX", 60)
    assert await attempt("client", 8640000) == [-1, 0]
    assert await redis_command("GET", bucket_keys[1]) is None
    assert await redis_command("GET", bucket_keys[2]) is None


async def test_wrong_type_and_missing_expiration(redis_case):
    keys, attempt = redis_case
    bucket_keys = keys("client")
    await redis_command("SET", bucket_keys[0], "8640000:1")
    assert await attempt("client", 8640000) == [-1, 0]
    await redis_command("DEL", bucket_keys[0])
    await redis_command("LPUSH", bucket_keys[0], "invalid")
    from app.core.redis_client import RedisUnavailable
    with pytest.raises(RedisUnavailable):
        await attempt("client", 8640000)
    assert await redis_command("GET", bucket_keys[1]) is None
    assert await redis_command("GET", bucket_keys[2]) is None


async def test_canonical_equivalence_and_independent_clients(redis_case):
    from starlette.requests import Request
    from app.api.routes.demo_intake import relay_client_identity
    keys, attempt = redis_case
    def canonical(value):
        return relay_client_identity(Request({"type": "http", "headers": [
            (b"x-foreman-demo-client-ip", value.encode())]}))
    ipv4 = canonical("192.0.2.1")
    mapped = canonical("::ffff:192.0.2.1")
    assert keys(ipv4) == keys(mapped)
    assert await attempt(ipv4, 8640000) == [1, 0]
    assert await attempt(mapped, 8640000) == [1, 0]
    assert await attempt(mapped, 8640000) == [1, 0]
    assert await attempt(ipv4, 8640000) == [0, 60]
    assert await attempt(canonical("2001:db8::1"), 8640000) == [1, 0]
