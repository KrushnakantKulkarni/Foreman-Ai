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
    from types import SimpleNamespace
    from uuid import uuid4
    from sqlalchemy import select

    from app.api.deps import get_current_user
    from app.api.routes import threads
    from app.core.config import settings
    from app.db.models import User, Agent, Thread, BudgetReservation
    from app.db.session import AsyncSessionLocal
    from app.core import budget
    from app.llm import openai_adapter
    from app.llm.models import LLMRequest, Message
    from tests.integration.test_budget_http import raw_resource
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
    request = LLMRequest(model="gpt-4", messages=[Message(role="user", content="Test kill switch")])

    async def respond(**kwargs):
        # Financial admission must commit before even the mocked provider dispatch.
        async with AsyncSessionLocal() as independent:
            reservation = (await independent.scalars(select(BudgetReservation))).one()
            assert reservation.user_id == user_id
            assert reservation.status == "reserved"
        return SimpleNamespace(
            model="gpt-4", usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            choices=[SimpleNamespace(message=SimpleNamespace(content="Acknowledged"))],
        )

    dispatch = AsyncMock(side_effect=respond)
    sdk = SimpleNamespace(
        chat=SimpleNamespace(completions=raw_resource(SimpleNamespace(create=dispatch), "openai")),
        close=AsyncMock(),
    )
    sdk_factory = Mock(return_value=sdk)
    monkeypatch.setattr(openai_adapter, "AsyncOpenAI", sdk_factory)
    adapters = []

    def make_adapter(**kwargs):
        adapter = openai_adapter.OpenAIAdapter(**kwargs)
        adapter.chat = AsyncMock(wraps=adapter.chat)
        adapter.aclose = AsyncMock(wraps=adapter.aclose)
        adapters.append(adapter)
        return adapter

    gateway = Mock(side_effect=make_adapter)
    compiler = Mock(wraps=threads.compile_agent_graph)
    reserve = AsyncMock(wraps=budget.reserve)
    monkeypatch.setattr(threads, "compile_agent_graph", compiler)
    monkeypatch.setattr(budget, "reserve", reserve)

    async def simulate_execution(*args, **kwargs):
        kwargs["graph_factory"](frozenset(agent.allowed_tools))
        response = await compiler.call_args.kwargs["gateway"].chat(request)
        assert response.content == "Acknowledged"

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
    monkeypatch.setattr(settings, "llm_model", "gpt-4")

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
        sdk_factory.assert_not_called()
        dispatch.assert_not_awaited()
        reserve.assert_not_awaited()
        assert (await db_session.scalars(select(BudgetReservation))).all() == []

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
        sdk_factory.assert_called_once()
        adapters[0].chat.assert_awaited_once_with(request)
        adapters[0].aclose.assert_awaited_once()
        sdk.close.assert_awaited_once()
        dispatch.assert_awaited_once()
        reserve.assert_awaited_once()
        reservation = (await db_session.scalars(select(BudgetReservation))).one()
        assert reservation.status == "settled"

    finally:
        app.dependency_overrides.pop(get_current_user, None)
