"""Public fixed windows: UTC minutes/hours/days, using Redis TIME only.

Boundary bursts can admit twice a window's allowance around a rollover.
One EVAL checks all state before writes; exceptional write failures can still
consume partial reservations because Lua errors do not roll back Redis writes.
Such outcomes fail closed without persistence, retries or refunds.
"""
from hashlib import sha256

from fastapi import HTTPException

from app.core.config import settings
from app.core.redis_client import redis_command


ADMISSION_SCRIPT = """
local now = tonumber(redis.call('TIME')[1])
local durations = {60, 3600, 86400}
local limits = {3, 60, 100}
local starts = {}
local counts = {}
local retry = 0
for i = 1, 3 do
    starts[i] = now - (now % durations[i])
    local raw = redis.call('GET', KEYS[i])
    counts[i] = 0
    if raw then
        if string.len(raw) > 32 then return {-1, 0} end
        local window, count = string.match(raw, '^(%d+):(%d+)$')
        local w, c = tonumber(window), tonumber(count)
        local ttl = redis.call('TTL', KEYS[i])
        if not w or not c or tostring(w) ~= window or tostring(c) ~= count
            or w > starts[i] or w % durations[i] ~= 0
            or c < 1 or c > limits[i] or ttl < 0 or ttl > durations[i] then
            return {-1, 0}
        end
        if w == starts[i] then counts[i] = c end
    end
    if counts[i] >= limits[i] then
        retry = math.max(retry, starts[i] + durations[i] - now)
    end
end
if retry > 0 then return {0, retry} end
for i = 1, 3 do
    redis.call('SET', KEYS[i], starts[i] .. ':' .. (counts[i] + 1),
        'EX', starts[i] + durations[i] - now)
end
return {1, 0}
"""


def admission_keys(identity: str) -> tuple[str, str, str]:
    # A common hash tag keeps all three script keys in one Redis Cluster slot.
    prefix = f"foreman:{{{settings.environment}:b010-public}}:"
    digest = sha256(identity.encode("ascii")).hexdigest()
    return prefix + "client:" + digest, prefix + "hour", prefix + "day"


async def admit_public_demo(identity: str) -> None:
    try:
        result = await redis_command("EVAL", ADMISSION_SCRIPT, 3, *admission_keys(identity))
        if (not isinstance(result, list) or len(result) != 2
                or any(type(item) is not int for item in result)
                or not (result == [1, 0] or result[0] == 0 and 1 <= result[1] <= 86400)):
            raise ValueError("Invalid admission result")
    except Exception:
        raise HTTPException(503, detail={"code": "demo_intake_unavailable"}) from None
    if result[0] == 0:
        raise HTTPException(429, detail={"code": "rate_limit_exceeded"},
                            headers={"Retry-After": str(result[1])})
