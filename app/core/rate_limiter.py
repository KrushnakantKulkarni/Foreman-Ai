from hashlib import sha256

from fastapi import HTTPException, Request

from app.core.config import settings
from app.core.redis_client import RedisUnavailable, redis_command
from app.documents.ingestion import require_resource_capacity, resource_admission_blocked, retain_resource_admission, wait_for_cleanup


RATE_LIMIT_SCRIPT = """
local count = redis.call('INCR', KEYS[1])

if count == 1 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
end

local ttl = redis.call('TTL', KEYS[1])

if ttl < 0 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
    ttl = tonumber(ARGV[1])
end

return {count, ttl}
"""


def limiter_unavailable():
    return HTTPException(
        status_code=503,
        detail={"code": "limiter_unavailable"},
    )


def client_identity(request: Request) -> str:
    if request.client is None:
        raise limiter_unavailable()

    return request.client.host


def limiter_key(operation: str, identity: str) -> str:
    digest = sha256(identity.encode("utf-8")).hexdigest()
    return f"foreman:{settings.environment}:limit:{operation}:{digest}"


async def enforce_rate_limit(
    operation: str,
    identity: str,
    *,
    limit: int,
    window_seconds: int = 60,
):
    key = limiter_key(operation, identity)

    try:
        result = await redis_command(
            "EVAL",
            RATE_LIMIT_SCRIPT,
            1,
            key,
            window_seconds,
        )

        if (
            not isinstance(result, list)
            or len(result) != 2
            or any(type(value) is not int for value in result)
            or result[0] < 1
            or not 0 <= result[1] <= window_seconds
        ):
            raise RedisUnavailable("Invalid limiter response")

        count, ttl = result

    except RedisUnavailable:
        raise limiter_unavailable() from None

    if count > limit:
        raise HTTPException(
            status_code=429,
            detail={"code": "rate_limit_exceeded"},
            headers={"Retry-After": str(max(1, ttl))},
        )

# Invoke concurrency protection

import asyncio
import sys
from contextlib import asynccontextmanager
from contextvars import ContextVar
from uuid import uuid4

import structlog


logger = structlog.get_logger()

INVOKE_CONCURRENCY_LIMIT = 2
INVOKE_TIMEOUT_SECONDS = 120
INVOKE_LEASE_SECONDS = 180

active_timeout: ContextVar[asyncio.Timeout | None] = ContextVar(
    "active_timeout", default=None
)


ACQUIRE_LEASE_SCRIPT = """
local clock = redis.call('TIME')
local now = tonumber(clock[1])
local duration = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])

redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)

if redis.call('ZCARD', KEYS[1]) >= limit then
    return 0
end

redis.call('ZADD', KEYS[1], now + duration, ARGV[1])
redis.call('EXPIRE', KEYS[1], duration + 1)

return 1
"""


RELEASE_LEASE_SCRIPT = """
return redis.call('ZREM', KEYS[1], ARGV[1])
"""


@asynccontextmanager
async def invoke_concurrency(user_id):
    require_resource_capacity()
    key = limiter_key("invoke-concurrency", str(user_id))
    lease_id = str(uuid4())

    try:
        acquired = await redis_command(
            "EVAL",
            ACQUIRE_LEASE_SCRIPT,
            1,
            key,
            lease_id,
            INVOKE_LEASE_SECONDS,
            INVOKE_CONCURRENCY_LIMIT,
        )

        if type(acquired) is not int or acquired not in (0, 1):
            raise RedisUnavailable("Invalid lease response")

    except RedisUnavailable:
        raise limiter_unavailable() from None

    if acquired == 0:
        raise HTTPException(
            status_code=429,
            detail={"code": "concurrency_limit_exceeded"},
            headers={"Retry-After": "5"},
        )

    timeout = asyncio.timeout(INVOKE_TIMEOUT_SECONDS)
    token = active_timeout.set(timeout)
    retain_lease = False
    try:
        async with timeout:
            require_resource_capacity()
            yield

    except TimeoutError:
        raise HTTPException(
            status_code=504,
            detail={"code": "invoke_timeout"},
        ) from None

    except BaseException as exc:
        from app.core.budget import BudgetCleanupUnconfirmed

        if isinstance(exc, BudgetCleanupUnconfirmed):
            retain_lease = True
            if not resource_admission_blocked.is_set():
                retain_resource_admission("budget session", exc)
        raise

    finally:
        active_timeout.reset(token)
        if retain_lease or resource_admission_blocked.is_set():
            logger.warning("invoke_lease_retained_unconfirmed_cleanup")
        else:
            primary = sys.exception()
            try:
                await wait_for_cleanup(asyncio.create_task(
                    redis_command("EVAL", RELEASE_LEASE_SCRIPT, 1, key, lease_id)
                ))
            except asyncio.CancelledError:
                if primary is None:
                    raise
            except RedisUnavailable:
                logger.warning("invoke_lease_release_failed")
