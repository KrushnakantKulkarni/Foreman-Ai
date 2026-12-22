import datetime as demo_datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import update, delete
from sqlalchemy.exc import SQLAlchemyError

from app.core.feature_flags import require_invokes_enabled
from app.db.models import FeatureFlag


async def test_enabled_flag(db_session):
    await require_invokes_enabled(db_session)


async def test_flag_changes_without_restart(db_session):
    await require_invokes_enabled(db_session)

    await db_session.execute(
        update(FeatureFlag)
        .where(FeatureFlag.name == "INVOKES_ENABLED")
        .values(enabled=False)
    )
    await db_session.commit()

    with pytest.raises(HTTPException) as captured:
        await require_invokes_enabled(db_session)

    assert captured.value.status_code == 503
    assert captured.value.detail["code"] == "invokes_disabled"

    await db_session.execute(
        update(FeatureFlag)
        .where(FeatureFlag.name == "INVOKES_ENABLED")
        .values(enabled=True)
    )
    await db_session.commit()

    await require_invokes_enabled(db_session)


async def test_missing_flag_fails_closed(db_session):
    await db_session.execute(
        delete(FeatureFlag).where(
            FeatureFlag.name == "INVOKES_ENABLED"
        )
    )
    await db_session.commit()

    with pytest.raises(HTTPException) as captured:
        await require_invokes_enabled(db_session)

    assert captured.value.status_code == 503
    assert captured.value.detail["code"] == (
        "feature_flags_unavailable"
    )


async def test_database_failure_fails_closed():
    session = AsyncMock()
    session.scalar.side_effect = SQLAlchemyError(
        "PRIVATE_DATABASE_ERROR"
    )

    with pytest.raises(HTTPException) as captured:
        await require_invokes_enabled(session)

    assert captured.value.status_code == 503
    assert captured.value.detail == {
        "code": "feature_flags_unavailable"
    }
    assert "PRIVATE_DATABASE_ERROR" not in str(captured.value)


@pytest.mark.parametrize("missing", [False, True])
async def test_invoke_kill_switch(
    client,
    db_session,
    monkeypatch,
    missing,
):
    from unittest.mock import Mock
    from uuid import uuid4

    from app.api.deps import get_current_user
    from app.api.routes import threads
    from app.core.config import settings
    from app.db.models import User, Agent, Thread
    from app.main import app

    owner = User(
        is_demo=True,
        demo_expires_at=(demo_datetime.datetime.now(demo_datetime.timezone.utc) + demo_datetime.timedelta(hours=24)),
        email=f"{uuid4()}@example.test",
        password_hash="test-only",
    )

    db_session.add(owner)
    await db_session.flush()

    agent = Agent(
        user_id=owner.id,
        name="Kill switch test",
        instructions="Test invocation",
        allowed_tools=[],
    )

    db_session.add(agent)
    await db_session.flush()

    thread = Thread(
        user_id=owner.id,
        agent_id=agent.id,
        status="idle",
    )

    db_session.add(thread)
    await db_session.flush()

    user_id = owner.id
    thread_id = thread.id

    if missing:
        await db_session.execute(
            delete(FeatureFlag).where(
                FeatureFlag.name == "INVOKES_ENABLED"
            )
        )
        expected_code = "feature_flags_unavailable"
    else:
        await db_session.execute(
            update(FeatureFlag)
            .where(FeatureFlag.name == "INVOKES_ENABLED")
            .values(enabled=False)
        )
        expected_code = "invokes_disabled"

    await db_session.commit()

    from langgraph.checkpoint.memory import InMemorySaver

    checkpointer = Mock()
    checkpointer.saver = InMemorySaver()
    checkpointer.setup = AsyncMock()
    checkpointer.close = AsyncMock()

    factory = Mock(return_value=checkpointer)
    gateway = Mock()

    async def simulate_execution(*args, **kwargs):
        kwargs["graph_factory"](frozenset(agent.allowed_tools))

        return {
            "thread_id": str(thread_id),
            "status": "idle",
        }

    execution = AsyncMock(side_effect=simulate_execution)

    monkeypatch.setattr(threads, "get_checkpointer", factory)
    monkeypatch.setattr(threads, "OpenAIAdapter", gateway)
    monkeypatch.setattr(threads, "invoke_thread", execution)

    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "openai_api_key", "test-only")
    monkeypatch.setattr(settings, "llm_model", "test-model")

    app.dependency_overrides[get_current_user] = lambda: user_id

    try:
        path = f"/threads/{thread_id}/invoke"
        payload = {"message": "Test kill switch"}

        response = await client.post(path, json=payload)

        assert response.status_code == 503
        assert response.json()["code"] == expected_code

        factory.assert_not_called()
        gateway.assert_not_called()
        execution.assert_not_called()

        if missing:
            db_session.add(
                FeatureFlag(
                    name="INVOKES_ENABLED",
                    enabled=True,
                )
            )
        else:
            await db_session.execute(
                update(FeatureFlag)
                .where(FeatureFlag.name == "INVOKES_ENABLED")
                .values(enabled=True)
            )

        await db_session.commit()

        response = await client.post(path, json=payload)

        assert response.status_code == 200
        assert response.json()["status"] == "idle"

        factory.assert_called_once()
        gateway.assert_called_once()
        execution.assert_awaited_once()

    finally:
        app.dependency_overrides.pop(get_current_user, None)
