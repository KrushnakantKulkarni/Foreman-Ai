import datetime as demo_datetime
import asyncio
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.core.idempotency import (
    reserve_request,
    find_replay,
    complete_request,
)
from app.db.models import User, Agent, Thread


@pytest.fixture
async def request_scope(db_session):
    user = User(
        is_demo=True,
        demo_expires_at=(demo_datetime.datetime.now(demo_datetime.timezone.utc) + demo_datetime.timedelta(hours=24)),
        email=f"{uuid4()}@example.test",
        password_hash="test-only",
    )

    db_session.add(user)
    await db_session.flush()

    agent = Agent(
        user_id=user.id,
        name="Idempotency test",
        instructions="Test",
        allowed_tools=[],
    )

    db_session.add(agent)
    await db_session.flush()

    thread = Thread(
        user_id=user.id,
        agent_id=agent.id,
        status="idle",
    )

    db_session.add(thread)
    await db_session.flush()

    scope = {
        "user_id": user.id,
        "thread_id": thread.id,
        "operation": "invoke",
        "key": str(uuid4()),
        "payload": {"message": "Test message"},
    }

    await db_session.commit()

    return scope


async def test_completed_request_replayed(
    db_session, request_scope
):
    assert await reserve_request(
        db_session, **request_scope
    ) is None

    response = {"status": "idle"}

    await complete_request(
        db_session,
        **request_scope,
        response=response,
    )

    assert await find_replay(
        db_session, **request_scope
    ) == response

    assert await reserve_request(
        db_session, **request_scope
    ) == response


async def test_changed_payload_conflict(
    db_session, request_scope
):
    await reserve_request(db_session, **request_scope)

    changed = {
        **request_scope,
        "payload": {"message": "Different message"},
    }

    with pytest.raises(HTTPException) as captured:
        await reserve_request(db_session, **changed)

    assert captured.value.status_code == 409
    assert captured.value.detail["code"] == (
        "idempotency_conflict"
    )


async def test_pending_request_blocks_retry(
    db_session, request_scope
):
    await reserve_request(db_session, **request_scope)

    with pytest.raises(HTTPException) as captured:
        await reserve_request(db_session, **request_scope)

    assert captured.value.status_code == 409
    assert captured.value.detail["code"] == (
        "idempotency_in_progress"
    )


async def test_operation_isolation(
    db_session, request_scope
):
    await reserve_request(db_session, **request_scope)

    resume_scope = {
        **request_scope,
        "operation": "resume",
    }

    assert await reserve_request(
        db_session, **resume_scope
    ) is None


async def test_atomic_concurrent_reservation(
    setup_and_teardown_db, request_scope
):
    async def attempt():
        async with setup_and_teardown_db() as session:
            try:
                result = await reserve_request(
                    session, **request_scope
                )
                assert result is None
                return "reserved"

            except HTTPException as exc:
                assert exc.status_code == 409
                return exc.detail["code"]

    results = await asyncio.gather(
        attempt(),
        attempt(),
    )

    assert sorted(results) == [
        "idempotency_in_progress",
        "reserved",
    ]


@pytest.mark.parametrize(
    "key",
    ["", "a" * 129, "invalid key", "invalid\nkey"],
)
async def test_invalid_key_rejected(
    db_session, request_scope, key
):
    scope = {**request_scope, "key": key}

    with pytest.raises(HTTPException) as captured:
        await reserve_request(db_session, **scope)

    assert captured.value.status_code == 400
    assert captured.value.detail["code"] == (
        "invalid_idempotency_key"
    )


@pytest.mark.parametrize("operation", ["invoke", "resume"])
async def test_http_idempotency(
    client,
    db_session,
    request_scope,
    monkeypatch,
    operation,
):
    from unittest.mock import AsyncMock, Mock
    from sqlalchemy import update

    from app.api.deps import get_current_user
    from app.api.routes import threads
    from app.agents import execution
    from app.core.config import settings
    from app.main import app

    user_id = request_scope["user_id"]
    thread_id = request_scope["thread_id"]
    run_id = uuid4()

    if operation == "resume":
        await db_session.execute(
            update(Thread)
            .where(Thread.id == thread_id)
            .values(
                run_id=run_id,
                status="waiting",
            )
        )
        await db_session.commit()

        payload = {
            "run_id": str(run_id),
            "approval_ids": [str(uuid4())],
            "decision": True,
        }

        changed_payload = {
            **payload,
            "decision": False,
        }
    else:
        payload = {"message": "Execute once"}
        changed_payload = {"message": "Different request"}

    expected = {
        "thread_id": str(thread_id),
        "status": "idle",
    }

    if operation == "resume":
        expected["approval_decision"] = True

    handler = AsyncMock(return_value=expected)

    checkpointer = Mock()
    checkpointer.setup = AsyncMock()
    checkpointer.close = AsyncMock()

    factory = Mock(return_value=checkpointer)

    monkeypatch.setattr(threads, "get_checkpointer", factory)
    monkeypatch.setattr(threads, "OpenAIAdapter", Mock())
    graph = Mock()
    graph.aget_state = AsyncMock(
        return_value=Mock(values={})
    )

    monkeypatch.setattr(
        threads,
        "compile_agent_graph",
        Mock(return_value=graph),
    )

    monkeypatch.setattr(settings, "openai_api_key", "test-only")
    monkeypatch.setattr(settings, "llm_model", "test-model")

    if operation == "invoke":
        monkeypatch.setattr(threads, "invoke_thread", handler)
    else:
        monkeypatch.setattr(execution, "resume_thread", handler)

    app.dependency_overrides[get_current_user] = lambda: user_id

    path = f"/threads/{thread_id}/{operation}"
    headers = {"Idempotency-Key": str(uuid4())}

    try:
        first = await client.post(
            path, json=payload, headers=headers
        )

        assert first.status_code == 200
        assert first.json() == expected

        # Simulate thread state changing after execution.
        await db_session.execute(
            update(Thread)
            .where(Thread.id == thread_id)
            .values(status="running", run_id=uuid4())
        )
        await db_session.commit()

        second = await client.post(
            path, json=payload, headers=headers
        )

        assert second.status_code == 200
        assert second.json() == first.json()

        conflict = await client.post(
            path,
            json=changed_payload,
            headers=headers,
        )

        assert conflict.status_code == 409
        assert conflict.json()["code"] == "idempotency_conflict"

        handler.assert_awaited_once()
        factory.assert_called_once()

    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_idempotency_tenant_isolation(
    db_session, request_scope
):
    await reserve_request(db_session, **request_scope)

    other_user = User(
        email=f"{uuid4()}@example.test",
        password_hash="test-only",
    )

    db_session.add(other_user)
    await db_session.flush()

    other_agent = Agent(
        user_id=other_user.id,
        name="Other tenant",
        instructions="Test",
        allowed_tools=[],
    )

    db_session.add(other_agent)
    await db_session.flush()

    other_thread = Thread(
        user_id=other_user.id,
        agent_id=other_agent.id,
        status="idle",
    )

    db_session.add(other_thread)
    await db_session.flush()

    other_scope = {
        **request_scope,
        "user_id": other_user.id,
        "thread_id": other_thread.id,
    }

    await db_session.commit()

    assert await find_replay(
        db_session, **other_scope
    ) is None

    assert await reserve_request(
        db_session, **other_scope
    ) is None

    await complete_request(
        db_session,
        **other_scope,
        response={"status": "idle"},
    )

    with pytest.raises(HTTPException) as captured:
        await find_replay(
            db_session, **request_scope
        )

    assert captured.value.detail["code"] == (
        "idempotency_in_progress"
    )


async def test_reservation_survives_execution_failure(
    setup_and_teardown_db,
    request_scope,
):
    async with setup_and_teardown_db() as session:
        await reserve_request(session, **request_scope)

        # Simulate failure after durable reservation.
        await session.rollback()

    async with setup_and_teardown_db() as session:
        with pytest.raises(HTTPException) as captured:
            await reserve_request(session, **request_scope)

        assert captured.value.status_code == 409
        assert captured.value.detail["code"] == (
            "idempotency_in_progress"
        )


@pytest.mark.parametrize("operation", ["invoke", "resume"])
async def test_http_replay_rejects_foreign_user(
    client,
    db_session,
    request_scope,
    monkeypatch,
    operation,
):
    from unittest.mock import Mock

    from app.api.deps import get_current_user
    from app.api.routes import threads
    from app.main import app

    thread_id = request_scope["thread_id"]

    if operation == "invoke":
        payload = {"message": "Private request"}
    else:
        payload = {
            "run_id": str(uuid4()),
            "approval_ids": [str(uuid4())],
            "decision": True,
        }

    scope = {
        **request_scope,
        "operation": operation,
        "payload": payload,
    }

    await reserve_request(db_session, **scope)

    await complete_request(
        db_session,
        **scope,
        response={"status": "PRIVATE_OWNER_RESPONSE"},
    )

    other_user = User(
        email=f"{uuid4()}@example.test",
        password_hash="test-only",
    )

    db_session.add(other_user)
    await db_session.commit()

    factory = Mock()

    monkeypatch.setattr(
        threads, "get_checkpointer", factory
    )

    app.dependency_overrides[get_current_user] = (
        lambda: other_user.id
    )

    try:
        response = await client.post(
            f"/threads/{thread_id}/{operation}",
            json=payload,
            headers={
                "Idempotency-Key": scope["key"]
            },
        )

        assert response.status_code == 404
        assert "PRIVATE_OWNER_RESPONSE" not in response.text

        factory.assert_not_called()

    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_completed_record_retention(
    db_session, request_scope
):
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import update

    from app.db.models import IdempotencyKey
    from app.core.idempotency import purge_completed_requests

    expired = {
        **request_scope,
        "key": str(uuid4()),
    }

    recent = {
        **request_scope,
        "key": str(uuid4()),
    }

    pending = {
        **request_scope,
        "key": str(uuid4()),
    }

    for scope in (expired, recent, pending):
        await reserve_request(db_session, **scope)

    for scope in (expired, recent):
        await complete_request(
            db_session,
            **scope,
            response={"status": "idle"},
        )

    old_time = datetime.now(timezone.utc) - timedelta(hours=25)

    await db_session.execute(
        update(IdempotencyKey).values(
            created_at=old_time
        )
    )

    from app.core.idempotency import hash_key

    await db_session.execute(
        update(IdempotencyKey)
        .where(
            IdempotencyKey.key_hash == hash_key(expired["key"])
        )
        .values(completed_at=old_time)
    )

    await db_session.commit()

    assert await purge_completed_requests(db_session) == 1

    assert await find_replay(
        db_session, **expired
    ) is None

    assert await find_replay(
        db_session, **recent
    ) == {"status": "idle"}

    with pytest.raises(HTTPException) as captured:
        await find_replay(db_session, **pending)

    assert captured.value.detail["code"] == (
        "idempotency_in_progress"
    )
