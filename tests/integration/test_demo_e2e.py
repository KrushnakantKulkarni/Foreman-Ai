from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.api.routes import threads
from app.auth.tokens import create_access_token
from app.core.config import settings
from app.db.models import DemoRequest, Thread, User
from app.llm.gateway import LLMGateway
from app.llm.models import LLMResponse, Usage


@pytest.mark.asyncio
async def test_complete_demo_access_lifecycle(
    client, db_session, monkeypatch
):
    email = "demo-e2e@example.com"
    password = "DemoTestPassword123!"

    gateway = AsyncMock(spec=LLMGateway)

    gateway.chat.return_value = LLMResponse(
        content="Hello from Foreman",
        model="mock-model",
        usage=Usage(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
        ),
        tool_calls=[],
    )

    provider = Mock(return_value=gateway)

    monkeypatch.setattr(settings, "openai_api_key", "test-key")
    monkeypatch.setattr(settings, "llm_model", "mock-model")
    monkeypatch.setattr(threads, "OpenAIAdapter", provider)

    # 1. Register through the public API.
    registered = await client.post(
        "/auth/register",
        json={
            "email": email,
            "password": password,
        },
    )

    assert registered.status_code == 201

    applicant = await db_session.scalar(
        select(User).where(User.email == email)
    )

    assert applicant is not None
    assert applicant.is_owner is False
    assert applicant.is_demo is False
    assert applicant.demo_expires_at is None

    # 2. Login using real credentials.
    login = await client.post(
        "/auth/login",
        json={
            "email": email,
            "password": password,
        },
    )

    assert login.status_code == 200

    headers = {
        "Authorization": (
            f"Bearer {login.json()['access_token']}"
        ),
        "Idempotency-Key": str(uuid4()),
    }

    # 3. Create an agent through the authenticated API.
    created_agent = await client.post(
        "/agents",
        headers=headers,
        json={
            "name": "Demo E2E Agent",
            "instructions": "Answer questions briefly.",
            "allowed_tools": [],
        },
    )

    assert created_agent.status_code == 201

    agent_id = UUID(created_agent.json()["id"])

    # Seed the thread using the real database.
    thread = Thread(
        user_id=applicant.id,
        agent_id=agent_id,
        status="idle",
    )

    db_session.add(thread)
    await db_session.commit()

    invoke_url = f"/threads/{thread.id}/invoke"
    payload = {"message": "Hello Foreman"}

    # 4. Unapproved users cannot invoke.
    blocked = await client.post(
        invoke_url,
        headers=headers,
        json=payload,
    )

    assert blocked.status_code == 403
    assert blocked.json()["code"] == "demo_required"

    provider.assert_not_called()
    gateway.chat.assert_not_awaited()

    # 5. Submit a public demo request.
    submitted = await client.post(
        "/demo-requests",
        json={
            "email": email,
            "name": "Demo E2E Applicant",
            "reason": "Evaluate Foreman",
        },
    )

    assert submitted.status_code == 202

    record = await db_session.scalar(
        select(DemoRequest).where(
            DemoRequest.email == email
        )
    )

    assert record is not None
    assert record.status == "pending"

    # 6. Pending application still cannot invoke.
    pending = await client.post(
        invoke_url,
        headers=headers,
        json=payload,
    )

    assert pending.status_code == 403
    assert pending.json()["code"] == "demo_required"

    provider.assert_not_called()

    # 7. Provision a trusted owner for this test.
    owner = User(
        email="demo-e2e-owner@example.com",
        password_hash="test-only",
        is_owner=True,
    )

    db_session.add(owner)
    await db_session.commit()

    owner_headers = {
        "Authorization": (
            f"Bearer {create_access_token(owner.id)}"
        )
    }

    # 8. Owner approves through the real API.
    approved = await client.post(
        f"/demo-requests/{record.id}/approve",
        headers=owner_headers,
    )

    assert approved.status_code == 200
    assert approved.json()["status"] == "approved"

    await db_session.refresh(applicant)
    await db_session.refresh(record)

    assert applicant.is_demo is True
    assert applicant.is_owner is False
    assert applicant.demo_expires_at > datetime.now(timezone.utc)
    assert record.status == "approved"
    assert record.decided_by == owner.id

    # 9. Same applicant JWT now permits execution.
    invoked = await client.post(
        invoke_url,
        headers=headers,
        json=payload,
    )

    assert invoked.status_code == 200
    assert invoked.json()["status"] == "idle"

    provider.assert_called_once()
    gateway.chat.assert_awaited_once()

    await db_session.refresh(thread)

    assert thread.status == "idle"
    assert thread.run_id is not None

    # 10. Replay must not call the provider again.
    replayed = await client.post(
        invoke_url,
        headers=headers,
        json=payload,
    )

    assert replayed.status_code == 200
    assert replayed.json() == invoked.json()

    provider.assert_called_once()
    gateway.chat.assert_awaited_once()

    # 11. Simulate demo expiration.
    applicant.demo_expires_at = (
        datetime.now(timezone.utc) - timedelta(seconds=1)
    )

    await db_session.commit()

    # 12. Expired users cannot replay or start new execution.
    for key in (headers["Idempotency-Key"], str(uuid4())):
        expired = await client.post(
            invoke_url,
            headers={
                **headers,
                "Idempotency-Key": key,
            },
            json=payload,
        )

        assert expired.status_code == 403
        assert expired.json()["code"] == "demo_expired"

    provider.assert_called_once()
    gateway.chat.assert_awaited_once()
