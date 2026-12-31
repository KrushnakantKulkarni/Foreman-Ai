"""Authenticated route + real disposable Redis + PostgreSQL owner queue."""
import asyncio
import os
from hashlib import sha256
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from app.auth.tokens import create_access_token
from app.core import demo_intake as admission
from app.core.config import settings
from app.core.redis_client import redis_command
from app.db.models import DemoRequest, User


async def test_thirty_clients_real_admission_persistence_and_owner_queue(client, db_session, monkeypatch):
    if os.environ.get("B010_DISPOSABLE_REDIS") != "1":
        pytest.skip("Explicit disposable Redis opt-in required")
    assert settings.environment == "local" and settings.local_redis_url
    assert not settings.upstash_redis_rest_url and not settings.upstash_redis_rest_token
    prefix = f"foreman:{{b010-combined-{uuid4().hex}}}:"
    used = set()

    def keys(identity):
        result = (prefix + sha256(identity.encode()).hexdigest(), prefix + "hour", prefix + "day")
        used.update(result)
        return result

    monkeypatch.setattr(admission, "admission_keys", keys)
    monkeypatch.setattr(settings, "demo_intake_enabled", True)
    secret = "synthetic-combined-test-only-" + "x" * 40
    monkeypatch.setattr(settings, "demo_intake_relay_secret", SecretStr(secret))
    path = "/internal/demo-requests/intake"

    async def submit(number):
        return await client.post(path, headers={"X-Foreman-Demo-Relay-Secret": secret,
            "X-Foreman-Demo-Client-IP": f"192.0.2.{number}"}, json={
                "name": "Synthetic applicant", "email": f"client-{number}@example.com", "reason": "Qualification"})

    try:
        responses = await asyncio.wait_for(asyncio.gather(*(submit(i) for i in range(1, 31))), 30)
        assert all(r.status_code == 202 and r.json() == {"status": "accepted"} for r in responses)
        assert await db_session.scalar(select(func.count()).select_from(DemoRequest)) == 30
        assert await db_session.scalar(select(func.count()).select_from(User)) == 0
        owner = User(email="owner@example.com", password_hash="synthetic", is_owner=True)
        db_session.add(owner)
        await db_session.commit()
        queue = await client.get("/demo-requests", headers={"Authorization": f"Bearer {create_access_token(owner.id)}"})
        assert queue.status_code == 200 and len(queue.json()) == 30
        assert {row["email"] for row in queue.json()} == {f"client-{i}@example.com" for i in range(1, 31)}
        seconds = int((await redis_command("TIME"))[0]) % 60
        if seconds > 50:
            await asyncio.sleep(60 - seconds + 0.1)
        duplicates = await asyncio.gather(submit(31), submit(31), submit(31))
        assert all(r.status_code == 202 and r.json() == {"status": "accepted"} for r in duplicates)
        assert await db_session.scalar(select(func.count()).select_from(DemoRequest)) == 31
        before = [await redis_command("GET", key) for key in keys("192.0.2.31")]
        blocked = await submit(31)
        assert blocked.status_code == 429 and 1 <= int(blocked.headers["Retry-After"]) <= 60
        assert [await redis_command("GET", key) for key in keys("192.0.2.31")] == before
        assert await db_session.scalar(select(func.count()).select_from(DemoRequest)) == 31
        assert await db_session.scalar(select(func.count()).select_from(User)) == 1
    finally:
        if used:
            await redis_command("DEL", *used)
