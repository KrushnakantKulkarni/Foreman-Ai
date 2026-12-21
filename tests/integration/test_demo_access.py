from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.api.routes import threads
from app.auth.tokens import create_access_token
from app.core.demo_access import require_demo_access
from app.db.models import Agent, Thread, User


pytestmark = pytest.mark.asyncio


async def create_user_thread(session, **access):
    user = User(
        email=f"{uuid4()}@example.com",
        password_hash="unused-test-hash",
        **access,
    )

    session.add(user)
    await session.flush()

    agent = Agent(
        user_id=user.id,
        name="Demo Agent",
        instructions="Answer questions",
        allowed_tools=[],
    )

    session.add(agent)
    await session.flush()

    thread = Thread(
        user_id=user.id,
        agent_id=agent.id,
        status="idle",
    )

    session.add(thread)
    await session.commit()

    return user, thread


@pytest.mark.parametrize(
    "access, expected_code",
    [
        ({}, "demo_required"),
        (
            {
                "is_demo": True,
                "demo_expires_at": None,
            },
            "demo_expired",
        ),
        (
            {
                "is_demo": True,
                "demo_expires_at": (
                    datetime.now(timezone.utc)
                    - timedelta(hours=1)
                ),
            },
            "demo_expired",
        ),
    ],
)
async def test_blocked_demo_makes_zero_provider_calls(
    client, db_session, monkeypatch, access, expected_code
):
    user, thread = await create_user_thread(
        db_session, **access
    )

    provider = Mock()
    checkpointer = Mock()
    execution = AsyncMock()
    replay = AsyncMock()

    monkeypatch.setattr(threads, "OpenAIAdapter", provider)
    monkeypatch.setattr(threads, "get_checkpointer", checkpointer)
    monkeypatch.setattr(threads, "invoke_thread", execution)
    monkeypatch.setattr(threads, "find_replay", replay)

    response = await client.post(
        f"/threads/{thread.id}/invoke",
        headers={
            "Authorization": (
                f"Bearer {create_access_token(user.id)}"
            ),
            "Idempotency-Key": str(uuid4()),
        },
        json={"message": "Hello"},
    )

    assert response.status_code == 403
    assert response.json()["code"] == expected_code

    provider.assert_not_called()
    checkpointer.assert_not_called()
    execution.assert_not_awaited()
    replay.assert_not_awaited()

    await db_session.refresh(thread)

    assert thread.status == "idle"
    assert thread.run_id is None


@pytest.mark.parametrize(
    "access",
    [
        {"is_owner": True},
        {
            "is_demo": True,
            "demo_expires_at": (
                datetime.now(timezone.utc)
                + timedelta(hours=24)
            ),
        },
    ],
)
async def test_authorized_demo_policy(db_session, access):
    user, thread = await create_user_thread(
        db_session, **access
    )

    await require_demo_access(db_session, user.id)


@pytest.mark.parametrize(
    "privileged_fields",
    [
        {"is_owner": True},
        {"is_demo": True},
        {"demo_expires_at": "2099-01-01T00:00:00Z"},
    ],
)
async def test_registration_rejects_privilege_injection(
    client, privileged_fields
):
    response = await client.post(
        "/auth/register",
        json={
            "email": "attacker@example.com",
            "password": "ValidTestPassword123!",
            **privileged_fields,
        },
    )

    assert response.status_code == 422
