from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from app.agents import execution
from app.api.routes import threads
from app.auth.tokens import create_access_token
from app.db.models import Agent, Thread, User


pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("operation", ["invoke", "resume"])
async def test_foreign_thread_access_denied(
    client, db_session, monkeypatch, operation
):
    expiry = datetime.now(timezone.utc) + timedelta(hours=24)

    owner = User(
        email="thread-owner@example.com",
        password_hash="test-only",
        is_demo=True,
        demo_expires_at=expiry,
    )

    attacker = User(
        email="attacker@example.com",
        password_hash="test-only",
        is_demo=True,
        demo_expires_at=expiry,
    )

    db_session.add_all([owner, attacker])
    await db_session.flush()

    agent = Agent(
        user_id=owner.id,
        name="Private Agent",
        instructions="Private instructions",
        allowed_tools=["send_email"],
    )

    db_session.add(agent)
    await db_session.flush()

    thread = Thread(
        user_id=owner.id,
        agent_id=agent.id,
        status=(
            "idle" if operation == "invoke"
            else "waiting_approval"
        ),
        run_id=None if operation == "invoke" else uuid4(),
    )

    db_session.add(thread)
    await db_session.commit()

    original_status = thread.status
    original_run_id = thread.run_id

    provider = Mock()
    checkpointer = Mock()
    invoke = AsyncMock()
    resume = AsyncMock()

    monkeypatch.setattr(threads, "OpenAIAdapter", provider)
    monkeypatch.setattr(threads, "get_checkpointer", checkpointer)
    monkeypatch.setattr(threads, "invoke_thread", invoke)
    monkeypatch.setattr(execution, "resume_thread", resume)

    if operation == "invoke":
        payload = {"message": "Access private agent"}
    else:
        payload = {
            "approval_ids": [str(uuid4())],
            "run_id": str(original_run_id),
            "decision": True,
        }

    response = await client.post(
        f"/threads/{thread.id}/{operation}",
        headers={
            "Authorization": (
                f"Bearer {create_access_token(attacker.id)}"
            )
        },
        json=payload,
    )

    assert response.status_code == 404

    provider.assert_not_called()
    checkpointer.assert_not_called()
    invoke.assert_not_awaited()
    resume.assert_not_awaited()

    await db_session.refresh(thread)

    assert thread.status == original_status
    assert thread.run_id == original_run_id
    assert thread.user_id == owner.id
