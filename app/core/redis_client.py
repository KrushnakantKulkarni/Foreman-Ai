import asyncio
import math
from urllib.parse import urlsplit

import httpx

from app.core.config import settings


class RedisUnavailable(Exception):
    pass


async def redis_command(*command):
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
            async with httpx.AsyncClient(
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                response = await client.post(
                    url,
                    headers={
                        "Authorization": f"Bearer {token}",
                    },
                    json=list(command),
                )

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
        TimeoutError,
        ValueError,
        TypeError,
    ):
        raise RedisUnavailable("Redis operation failed") from None
