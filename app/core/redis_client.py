import asyncio
import math
from urllib.parse import urlsplit

import httpx
import redis.asyncio as redis_async
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

from app.core.config import settings, validate_local_redis_url
from app.documents.ingestion import cleanup_resource


class RedisUnavailable(Exception):
    pass


class RedisCleanupUnconfirmed(RedisUnavailable):
    def __init__(self):
        super().__init__("Redis operation failed")


async def redis_command(*command):
    if settings.local_redis_url:
        return await _native_redis_command(*command)

    url = settings.upstash_redis_rest_url
    token = settings.upstash_redis_rest_token
    timeout = settings.redis_timeout_seconds

    if not url or not token:
        raise RedisUnavailable("Redis configuration missing")

    try:
        parsed = urlsplit(url)

        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
        ):
            raise ValueError("Invalid Redis endpoint")

        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Invalid Redis timeout")

        async with asyncio.timeout(timeout):
            client = httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
            )
            try:
                response = await client.post(
                    url,
                    headers={
                        "Authorization": f"Bearer {token}",
                    },
                    json=list(command),
                )
            finally:
                await cleanup_resource(client.aclose, "Redis HTTP client", timeout=timeout,
                                       error=RedisCleanupUnconfirmed())

            response.raise_for_status()
            payload = response.json()

            if (
                not isinstance(payload, dict)
                or "error" in payload
                or "result" not in payload
            ):
                raise ValueError("Invalid Redis response")

            return payload["result"]

    except (
        httpx.HTTPError,
        httpx.InvalidURL,
        OSError,
        TimeoutError,
        ValueError,
        TypeError,
    ):
        raise RedisUnavailable("Redis operation failed") from None


async def _native_redis_command(*command):
    timeout = settings.redis_timeout_seconds
    client = None
    try:
        if settings.environment != "local":
            raise ValueError("Native Redis is local-only")
        if settings.upstash_redis_rest_url or settings.upstash_redis_rest_token:
            raise ValueError("Ambiguous Redis configuration")
        url = validate_local_redis_url(settings.local_redis_url)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Invalid Redis timeout")

        async with asyncio.timeout(timeout):
            client = redis_async.Redis.from_url(
                url,
                socket_connect_timeout=timeout,
                socket_timeout=timeout,
                retry=Retry(NoBackoff(), 0),
                retry_on_timeout=False,
                decode_responses=False,
            )
            result = await client.execute_command(*command)
            if command and str(command[0]).upper() == "PING":
                if result is True or result == b"PONG" or result == "PONG":
                    return "PONG"
                raise ValueError("Invalid PING response")
            return result
    except (RedisError, TimeoutError, OSError, ValueError, TypeError):
        raise RedisUnavailable("Redis operation failed") from None
    finally:
        if client is not None:
            await cleanup_resource(client.aclose, "native Redis client", timeout=timeout,
                                   error=RedisCleanupUnconfirmed())
