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


@pytest.mark.parametrize("operation", ["invoke", "resume", "expire"])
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
                status="waiting_approval",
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
    elif operation == "expire":
        await db_session.execute(
            update(Thread)
            .where(Thread.id == thread_id)
            .values(
                run_id=run_id,
                status="waiting_approval",
            )
        )
        await db_session.commit()

        payload = {
            "run_id": str(run_id),
            "approval_ids": [str(uuid4())],
        }

        changed_payload = {
            **payload,
            "approval_ids": [str(uuid4())],
        }
    else:
        payload = {"message": "Execute once"}
        changed_payload = {"message": "Different request"}

    expected = {
        "thread_id": str(thread_id),
        "status": "idle",
    }

    if operation == "resume":
        expected["run_id"] = str(run_id)
        expected["approval_decision"] = True
    elif operation == "expire":
        expected["execution_outcome"] = "expired"
        expected["approval_ids"] = payload["approval_ids"]

    async def fake_handler(session, **kwargs):
        scope = kwargs["idempotency"]
        assert scope is not None
        assert await reserve_request(session, **scope, run_id=run_id, commit=False) is None
        await complete_request(session, **scope, response=expected, run_id=run_id, commit=True)
        return expected

    handler = AsyncMock(side_effect=fake_handler)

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

    path = f"/threads/{thread_id}/{'approvals/expire' if operation == 'expire' else operation}"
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


@pytest.mark.parametrize("operation", ["invoke", "resume", "expire"])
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
    elif operation == "expire":
        payload = {
            "run_id": str(uuid4()),
            "approval_ids": [str(uuid4())],
        }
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
            f"/threads/{thread_id}/{'approvals/expire' if operation == 'expire' else operation}",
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

    # Terminal failed and outcome_unknown records are retained past 24h too.
    failed = {**request_scope, "key": str(uuid4())}
    uncertain = {**request_scope, "key": str(uuid4())}
    from app.core.idempotency import fail_request
    for scope, status in ((failed, "failed"), (uncertain, "outcome_unknown")):
        await reserve_request(db_session, **scope)
        await fail_request(db_session, **scope, status=status)
    await db_session.execute(update(IdempotencyKey).values(created_at=old_time))
    await db_session.commit()
    assert await purge_completed_requests(db_session) == 0
    for scope, expected_code in (
        (failed, "idempotency_failed"),
        (uncertain, "idempotency_outcome_unknown"),
    ):
        with pytest.raises(HTTPException) as captured:
            await find_replay(db_session, **scope)
        assert captured.value.detail["code"] == expected_code


async def test_b004b2_invoke_atomic_admission_failure_and_replay(
    setup_and_teardown_db, client, request_scope, monkeypatch
):
    from unittest.mock import AsyncMock
    from sqlalchemy import select
    from app.agents import execution
    from app.api.routes import threads
    from app.auth.tokens import create_access_token
    from app.core.config import settings
    from app.db.models import IdempotencyKey
    from app.llm.models import LLMResponse, Usage

    user_id = request_scope["user_id"]
    thread_id = request_scope["thread_id"]
    headers = {
        "Authorization": f"Bearer {create_access_token(user_id)}",
        "Idempotency-Key": str(uuid4()),
    }
    payload = {"message": "Run once"}
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow_chat(request):
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        raise RuntimeError("provider exploded")

    gateway = AsyncMock()
    gateway.chat.side_effect = slow_chat
    monkeypatch.setattr(settings, "openai_api_key", "test-only")
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_model", "mock-model")
    monkeypatch.setattr(settings, "checkpoint_auto_setup", False)
    monkeypatch.setattr(threads, "OpenAIAdapter", lambda **_: gateway)
    monkeypatch.setattr(threads, "metered_chat", lambda **kw: gateway.chat(kw["request"]))

    # Concurrent duplicate invoke with same key: only one runs, second gets 409 idempotency_in_progress.
    from httpx import ASGITransport, AsyncClient
    from app.main import app

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as ac:
        first_task = asyncio.create_task(ac.post(f"/threads/{thread_id}/invoke", headers=headers, json=payload))
        await asyncio.wait_for(entered.wait(), timeout=5)

        # Reservation is durably linked to thread.run_id while executing (BAC-023.4).
        async with setup_and_teardown_db() as s:
            thread = await s.get(Thread, thread_id)
            rec = await s.scalar(select(IdempotencyKey).where(IdempotencyKey.thread_id == thread_id))
            assert thread.status == "running"
            assert rec is not None and rec.status == "pending" and rec.run_id == thread.run_id
            run_id = thread.run_id

        dup = await ac.post(f"/threads/{thread_id}/invoke", headers=headers, json=payload)
        assert dup.status_code == 409
        assert dup.json()["code"] == "idempotency_in_progress"

        release.set()
        first = await asyncio.wait_for(first_task, timeout=10)
        assert first.status_code == 500
        assert calls == 1

        # Terminal failure is finalized atomically with thread state (BAC-023.5).
        async with setup_and_teardown_db() as s:
            thread = await s.get(Thread, thread_id)
            rec = await s.scalar(select(IdempotencyKey).where(IdempotencyKey.thread_id == thread_id))
            assert (thread.status, thread.execution_outcome, thread.execution_error_code) == (
                "blocked", "failed", "execution_failed"
            )
            assert rec.status == "failed" and rec.run_id == run_id and rec.completed_at is None

        retry = await ac.post(f"/threads/{thread_id}/invoke", headers=headers, json=payload)
        assert retry.status_code == 409
        assert retry.json()["code"] == "idempotency_failed"
        assert calls == 1

        # Changed payload still returns idempotency_conflict (BAC-023.2).
        conflict = await ac.post(
            f"/threads/{thread_id}/invoke", headers=headers, json={"message": "Changed"}
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "idempotency_conflict"

    # Successful invoke persists completed replay + run_id atomically (BAC-023.1).
    from uuid import UUID
    async with setup_and_teardown_db() as s:
        t = await s.get(Thread, thread_id)
        t.status = "idle"
        await s.commit()

    ok_gateway = AsyncMock()
    ok_gateway.chat.return_value = LLMResponse(
        content="All good", model="mock-model",
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    monkeypatch.setattr(threads, "OpenAIAdapter", lambda **_: ok_gateway)
    monkeypatch.setattr(threads, "metered_chat", lambda **kw: ok_gateway.chat(kw["request"]))
    ok_headers = {**headers, "Idempotency-Key": str(uuid4())}
    ok1 = await client.post(f"/threads/{thread_id}/invoke", headers=ok_headers, json=payload)
    assert ok1.status_code == 200
    ok2 = await client.post(f"/threads/{thread_id}/invoke", headers=ok_headers, json=payload)
    assert ok2.status_code == 200 and ok2.json() == ok1.json()
    ok_gateway.chat.assert_awaited_once()
    async with setup_and_teardown_db() as s:
        rec = await s.scalar(
            select(IdempotencyKey).where(
                IdempotencyKey.thread_id == thread_id,
                IdempotencyKey.run_id == UUID(ok1.json()["run_id"]),
            )
        )
        assert rec is not None and rec.status == "completed" and rec.completed_at is not None


async def test_b004b2_sensitive_resume_uncertain_recovery_and_atomicity(
    setup_and_teardown_db, client, monkeypatch
):
    from unittest.mock import AsyncMock
    from uuid import UUID
    from sqlalchemy import select
    from app.agents import execution
    from app.agents.graph import compile_agent_graph
    from app.auth.tokens import create_access_token
    from app.checkpointer.postgres_saver import get_checkpointer
    from app.core.config import settings
    from app.db.models import Approval, IdempotencyKey
    from app.llm.models import LLMResponse, ToolCall as LLMToolCall, Usage

    async with setup_and_teardown_db() as s:
        user = User(email=f"{uuid4()}@example.test", password_hash="test", is_owner=True)
        s.add(user)
        await s.flush()
        agent = Agent(user_id=user.id, name="Test", instructions="Test", allowed_tools=["send_email"])
        s.add(agent)
        await s.flush()
        thread = Thread(user_id=user.id, agent_id=agent.id)
        s.add(thread)
        await s.commit()
        owner, tid = user.id, thread.id

    gateway = AsyncMock()
    gateway.chat.return_value = LLMResponse(
        content="",
        tool_calls=[LLMToolCall(id="c1", name="send_email", arguments={"to": "a@example.test", "subject": "S", "body": "B"})],
        model="mock",
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "checkpoint_auto_setup", False)

    cp = get_checkpointer()
    await cp.setup()
    try:
        graph = compile_agent_graph(cp.saver, gateway=gateway, model="mock")
        async with setup_and_teardown_db() as s:
            invoked = await execution.invoke_thread(
                s, thread_id=tid, user_id=owner, message="Send", graph=graph,
            )
    finally:
        await cp.close()

    run_id = UUID(invoked["run_id"])
    approval_ids = [UUID(a) for a in invoked["approval_ids"]]
    key = str(uuid4())
    payload = {"run_id": str(run_id), "approval_ids": [str(a) for a in approval_ids], "decision": True}
    headers = {"Authorization": f"Bearer {create_access_token(owner)}", "Idempotency-Key": key}
    scope = {"user_id": owner, "thread_id": tid, "operation": "resume", "key": key, "payload": payload}

    # Cancellation during admission before commit rolls back thread, approval, and reservation atomically.
    cp = get_checkpointer()
    await cp.setup()
    try:
        graph = compile_agent_graph(cp.saver)
        real_aget = graph.aget_state

        async def cancel_aget(*args, **kwargs):
            raise asyncio.CancelledError()

        graph.aget_state = cancel_aget
        async with setup_and_teardown_db() as s:
            with pytest.raises(asyncio.CancelledError):
                await execution.resume_thread(
                    s, thread_id=tid, user_id=owner, run_id=run_id,
                    approval_ids=approval_ids, decision=True, graph=graph, idempotency=scope,
                )
        async with setup_and_teardown_db() as s:
            assert (await s.get(Thread, tid)).status == "waiting_approval"
            assert (await s.get(Approval, approval_ids[0])).status == "pending"
            assert await s.scalar(select(IdempotencyKey).where(IdempotencyKey.thread_id == tid)) is None

        # Completion atomicity: if complete_request fails, thread does not commit as idle/completed.
        graph.aget_state = real_aget
        real_complete = execution.complete_request
        monkeypatch.setattr(execution, "complete_request", AsyncMock(side_effect=RuntimeError("complete boom")))
        monkeypatch.setattr(execution, "execute_audited", AsyncMock(return_value={"status": "mocked"}))
        async with setup_and_teardown_db() as s:
            with pytest.raises(RuntimeError, match="complete boom"):
                await execution.resume_thread(
                    s, thread_id=tid, user_id=owner, run_id=run_id,
                    approval_ids=approval_ids, decision=True, graph=graph, idempotency=scope,
                )
        monkeypatch.setattr(execution, "complete_request", real_complete)
        async with setup_and_teardown_db() as s:
            thread = await s.get(Thread, tid)
            approval = await s.get(Approval, approval_ids[0])
            rec = await s.scalar(select(IdempotencyKey).where(IdempotencyKey.thread_id == tid))
            assert (thread.status, thread.execution_outcome) == ("blocked", "outcome_unknown")
            assert approval.status == "approved" and approval.execution_started_at is not None
            assert rec.status == "outcome_unknown" and rec.run_id == run_id and rec.completed_at is None
    finally:
        await cp.close()

    # Retrying the same key reports outcome_unknown (never indefinite in_progress or retry).
    replay = await client.post(f"/threads/{tid}/resume", headers=headers, json=payload)
    assert replay.status_code == 409
    assert replay.json()["code"] == "idempotency_outcome_unknown"

    # Recovery never enables retry of a previously claimed action (BAC-023.6).
    rec_resp = await client.post(
        f"/threads/{tid}/recover",
        headers={"Authorization": f"Bearer {create_access_token(owner)}"},
        json={"run_id": str(run_id)},
    )
    assert rec_resp.status_code == 409
    new_key_resp = await client.post(
        f"/threads/{tid}/resume",
        headers={"Authorization": f"Bearer {create_access_token(owner)}", "Idempotency-Key": str(uuid4())},
        json=payload,
    )
    assert new_key_resp.status_code == 409


async def test_b004b2_fail_request_atomicity_keeps_thread_running(
    setup_and_teardown_db, request_scope, monkeypatch
):
    from unittest.mock import AsyncMock
    from sqlalchemy import select
    from app.agents import execution
    from app.db.models import IdempotencyKey

    user_id = request_scope["user_id"]
    thread_id = request_scope["thread_id"]
    run_id = uuid4()

    async with setup_and_teardown_db() as s:
        t = await s.get(Thread, thread_id)
        t.status = "running"
        t.run_id = run_id
        t.execution_outcome = "running"
        await reserve_request(s, **request_scope, run_id=run_id, commit=True)

    monkeypatch.setattr(execution, "fail_request", AsyncMock(side_effect=RuntimeError("fail boom")))
    async with setup_and_teardown_db() as s:
        with pytest.raises(RuntimeError, match="original"):
            async with execution.execution_lifecycle(
                s, thread_id=thread_id, user_id=user_id, run_id=run_id, idempotency=request_scope,
            ):
                raise RuntimeError("original")

    async with setup_and_teardown_db() as s:
        t = await s.get(Thread, thread_id)
        rec = await s.scalar(select(IdempotencyKey).where(IdempotencyKey.thread_id == thread_id))
        assert t.status == "running"
        assert rec.status == "pending" and rec.run_id == run_id


async def test_b004b2_expire_endpoint_real_idempotency_and_concurrency(
    setup_and_teardown_db, client, monkeypatch
):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock
    from uuid import UUID
    from sqlalchemy import select
    from app.agents import execution
    from app.agents.graph import compile_agent_graph
    from app.auth.tokens import create_access_token
    from app.checkpointer.postgres_saver import get_checkpointer
    from app.core.config import settings
    from app.db.models import Approval, IdempotencyKey
    from app.llm.models import LLMResponse, ToolCall as LLMToolCall, Usage

    async with setup_and_teardown_db() as s:
        user = User(email=f"{uuid4()}@example.test", password_hash="test", is_owner=True)
        s.add(user)
        await s.flush()
        agent = Agent(user_id=user.id, name="Test", instructions="Test", allowed_tools=["send_email"])
        s.add(agent)
        await s.flush()
        thread = Thread(user_id=user.id, agent_id=agent.id)
        s.add(thread)
        await s.commit()
        owner, tid = user.id, thread.id

    gateway = AsyncMock()
    gateway.chat.return_value = LLMResponse(
        content="",
        tool_calls=[LLMToolCall(id="c1", name="send_email", arguments={"to": "a@example.test", "subject": "S", "body": "B"})],
        model="mock",
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "checkpoint_auto_setup", False)

    cp = get_checkpointer()
    await cp.setup()
    try:
        graph = compile_agent_graph(cp.saver, gateway=gateway, model="mock")
        async with setup_and_teardown_db() as s:
            invoked = await execution.invoke_thread(
                s, thread_id=tid, user_id=owner, message="Send", graph=graph,
            )
    finally:
        await cp.close()

    run_id = UUID(invoked["run_id"])
    aid = UUID(invoked["approval_ids"][0])
    async with setup_and_teardown_db() as s:
        (await s.get(Approval, aid)).expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        await s.commit()

    headers = {"Authorization": f"Bearer {create_access_token(owner)}", "Idempotency-Key": str(uuid4())}
    payload = {"run_id": str(run_id), "approval_ids": [str(aid)]}
    r1, r2 = await asyncio.gather(
        client.post(f"/threads/{tid}/approvals/expire", headers=headers, json=payload),
        client.post(f"/threads/{tid}/approvals/expire", headers=headers, json=payload),
    )
    statuses = sorted([r1.status_code, r2.status_code])
    assert statuses in ([200, 200], [200, 409])
    if 409 in statuses:
        conflict_resp = r1 if r1.status_code == 409 else r2
        assert conflict_resp.json()["code"] == "idempotency_in_progress"
    ok_resp = r1 if r1.status_code == 200 else r2
    assert ok_resp.json()["execution_outcome"] == "expired"

    # Subsequent replay returns identical response; changed payload conflicts.
    replay = await client.post(f"/threads/{tid}/approvals/expire", headers=headers, json=payload)
    assert replay.status_code == 200 and replay.json() == ok_resp.json()
    conflict = await client.post(
        f"/threads/{tid}/approvals/expire", headers=headers, json={**payload, "approval_ids": [str(uuid4())]}
    )
    assert conflict.status_code == 409 and conflict.json()["code"] == "idempotency_conflict"
    async with setup_and_teardown_db() as s:
        rec = await s.scalar(select(IdempotencyKey).where(IdempotencyKey.thread_id == tid, IdempotencyKey.operation == "expire"))
        assert rec is not None and rec.status == "completed" and rec.run_id == run_id


async def test_b004b2_legacy_reservation_and_pending_linked_outcome(
    db_session, request_scope
):
    from app.db.models import IdempotencyKey
    from app.core.idempotency import hash_key

    # Legacy pending reservation (run_id IS NULL) stays fail-closed as idempotency_in_progress.
    legacy = {**request_scope, "key": str(uuid4())}
    await reserve_request(db_session, **legacy)
    rec = await db_session.get(
        IdempotencyKey,
        (legacy["user_id"], legacy["thread_id"], legacy["operation"], hash_key(legacy["key"])),
    )
    assert rec.run_id is None
    with pytest.raises(HTTPException) as exc:
        await find_replay(db_session, **legacy)
    assert exc.value.status_code == 409 and exc.value.detail["code"] == "idempotency_in_progress"

    # Pending reservation stays idempotency_in_progress even if thread.execution_outcome is outcome_unknown (no inference).
    linked = {**request_scope, "key": str(uuid4())}
    run_id = uuid4()
    thread = await db_session.get(Thread, linked["thread_id"])
    thread.run_id = run_id
    thread.status = "blocked"
    thread.execution_outcome = "outcome_unknown"
    await reserve_request(db_session, **linked, run_id=run_id)
    with pytest.raises(HTTPException) as exc:
        await find_replay(db_session, **linked)
    assert exc.value.status_code == 409 and exc.value.detail["code"] == "idempotency_in_progress"


async def test_b004d_cancellation_after_reservation_insertion(
    setup_and_teardown_db, monkeypatch
):
    from unittest.mock import AsyncMock
    from uuid import UUID
    from sqlalchemy import select
    from app.agents import execution
    from app.agents.graph import compile_agent_graph
    from app.checkpointer.postgres_saver import get_checkpointer
    from app.core.config import settings
    from app.db.models import Approval, IdempotencyKey
    from app.llm.models import LLMResponse, ToolCall as LLMToolCall, Usage

    async with setup_and_teardown_db() as s:
        user = User(email=f"{uuid4()}@example.test", password_hash="test", is_owner=True)
        s.add(user)
        await s.flush()
        agent = Agent(user_id=user.id, name="Test", instructions="Test", allowed_tools=["send_email"])
        s.add(agent)
        await s.flush()
        thread = Thread(user_id=user.id, agent_id=agent.id)
        s.add(thread)
        await s.commit()
        owner, tid = user.id, thread.id

    real_reserve = execution.reserve_request

    async def reserve_then_cancel(session, **kwargs):
        assert await real_reserve(session, **kwargs) is None
        raise asyncio.CancelledError()

    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "checkpoint_auto_setup", False)
    gateway = AsyncMock()
    gateway.chat.return_value = LLMResponse(
        content="",
        tool_calls=[LLMToolCall(id="c1", name="send_email", arguments={"to": "a@example.test", "subject": "S", "body": "B"})],
        model="mock",
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )

    cp = get_checkpointer()
    await cp.setup()
    try:
        graph = compile_agent_graph(cp.saver, gateway=gateway, model="mock")
        # 1. Cancel invoke_thread right after reserve_request inserts the pending row.
        invoke_scope = {
            "user_id": owner, "thread_id": tid, "operation": "invoke",
            "key": str(uuid4()), "payload": {"message": "Send"},
        }
        monkeypatch.setattr(execution, "reserve_request", reserve_then_cancel)
        async with setup_and_teardown_db() as s:
            with pytest.raises(asyncio.CancelledError):
                await execution.invoke_thread(
                    s, thread_id=tid, user_id=owner, message="Send", graph=graph, idempotency=invoke_scope,
                )
        async with setup_and_teardown_db() as s:
            assert (await s.get(Thread, tid)).status == "idle"
            assert await s.scalar(select(IdempotencyKey).where(IdempotencyKey.thread_id == tid)) is None

        # 2. Interrupt normally, then cancel resume_thread right after reserve_request inserts the row.
        monkeypatch.setattr(execution, "reserve_request", real_reserve)
        async with setup_and_teardown_db() as s:
            invoked = await execution.invoke_thread(
                s, thread_id=tid, user_id=owner, message="Send", graph=graph,
            )
        run_id = UUID(invoked["run_id"])
        approval_ids = [UUID(a) for a in invoked["approval_ids"]]
        resume_scope = {
            "user_id": owner, "thread_id": tid, "operation": "resume",
            "key": str(uuid4()),
            "payload": {"run_id": str(run_id), "approval_ids": [str(a) for a in approval_ids], "decision": True},
        }
        monkeypatch.setattr(execution, "reserve_request", reserve_then_cancel)
        async with setup_and_teardown_db() as s:
            with pytest.raises(asyncio.CancelledError):
                await execution.resume_thread(
                    s, thread_id=tid, user_id=owner, run_id=run_id,
                    approval_ids=approval_ids, decision=True, graph=graph, idempotency=resume_scope,
                )
        async with setup_and_teardown_db() as s:
            assert (await s.get(Thread, tid)).status == "waiting_approval"
            approval = await s.get(Approval, approval_ids[0])
            assert approval.status == "pending" and approval.execution_started_at is None
            assert await s.scalar(select(IdempotencyKey).where(IdempotencyKey.thread_id == tid)) is None
    finally:
        await cp.close()


async def test_b004b2_additive_migration_preserves_legacy_reservation(db_session, request_scope):
    import runpy
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text

    key_h = "a" * 64
    await db_session.execute(text("ALTER TABLE idempotency_keys DROP COLUMN run_id"))
    await db_session.execute(
        text(
            "INSERT INTO idempotency_keys (user_id, thread_id, operation, key_hash, request_hash, status) "
            "VALUES (:uid, :tid, 'invoke', :kh, :rh, 'pending')"
        ),
        {"uid": request_scope["user_id"], "tid": request_scope["thread_id"], "kh": key_h, "rh": "b" * 64},
    )
    migration = runpy.run_path("alembic/versions/b004b2_idempotency_run_id.py")
    conn = await db_session.connection()

    def run_fn(fn):
        def inner(sync_conn):
            with Operations.context(MigrationContext.configure(sync_conn)):
                fn()
        return inner

    await conn.run_sync(run_fn(migration["upgrade"]))
    assert await db_session.scalar(
        text("SELECT run_id FROM idempotency_keys WHERE key_hash = :kh"), {"kh": key_h}
    ) is None
    assert await db_session.scalar(
        text("SELECT status FROM idempotency_keys WHERE key_hash = :kh"), {"kh": key_h}
    ) == "pending"
    await conn.run_sync(run_fn(migration["downgrade"]))
    await conn.run_sync(run_fn(migration["upgrade"]))
    await db_session.commit()


async def test_rev_d07_concurrent_http_resume_idempotency(
    setup_and_teardown_db, client, monkeypatch
):
    from dataclasses import replace
    from unittest.mock import AsyncMock
    from uuid import UUID
    from sqlalchemy import select
    from app.agents import execution
    from app.agents.graph import compile_agent_graph
    from app.auth.tokens import create_access_token
    from app.checkpointer.postgres_saver import get_checkpointer
    from app.core.config import settings
    from app.db.models import Approval, IdempotencyKey
    from app.llm.models import LLMResponse, ToolCall as LLMToolCall, Usage

    async with setup_and_teardown_db() as s:
        user = User(email=f"{uuid4()}@example.test", password_hash="test", is_owner=True)
        s.add(user)
        await s.flush()
        agent = Agent(user_id=user.id, name="Test", instructions="Test", allowed_tools=["send_email"])
        s.add(agent)
        await s.flush()
        thread = Thread(user_id=user.id, agent_id=agent.id)
        s.add(thread)
        await s.commit()
        owner, tid = user.id, thread.id

    gateway = AsyncMock()
    gateway.chat.return_value = LLMResponse(
        content="",
        tool_calls=[LLMToolCall(id="c1", name="send_email", arguments={"to": "a@example.test", "subject": "S", "body": "B"})],
        model="mock",
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "checkpoint_auto_setup", False)

    cp = get_checkpointer()
    await cp.setup()
    try:
        graph = compile_agent_graph(cp.saver, gateway=gateway, model="mock")
        async with setup_and_teardown_db() as s:
            invoked = await execution.invoke_thread(
                s, thread_id=tid, user_id=owner, message="Send", graph=graph,
            )
    finally:
        await cp.close()

    run_id = UUID(invoked["run_id"])
    aid = UUID(invoked["approval_ids"][0])
    entered = asyncio.Event()
    release = asyncio.Event()

    async def gated_send(to, subject, body):
        entered.set()
        await release.wait()
        return {"status": "mocked", "to": to, "subject": subject}

    handler = AsyncMock(side_effect=gated_send)
    orig_get_tool = execution.get_tool
    monkeypatch.setattr(
        execution, "get_tool",
        lambda name: replace(orig_get_tool(name), handler=handler) if name == "send_email" else orig_get_tool(name),
    )

    headers = {"Authorization": f"Bearer {create_access_token(owner)}", "Idempotency-Key": str(uuid4())}
    payload = {"run_id": str(run_id), "approval_ids": [str(aid)], "decision": True}

    first_task = asyncio.create_task(client.post(f"/threads/{tid}/resume", headers=headers, json=payload))
    await asyncio.wait_for(entered.wait(), timeout=5)

    # Reservation is durably linked while first resume is actively executing.
    async with setup_and_teardown_db() as s:
        thread = await s.get(Thread, tid)
        approval = await s.get(Approval, aid)
        rec = await s.scalar(select(IdempotencyKey).where(IdempotencyKey.thread_id == tid))
        assert thread.status == "running"
        assert approval.execution_started_at is not None
        assert rec is not None and rec.status == "pending" and rec.run_id == run_id

    dup = await client.post(f"/threads/{tid}/resume", headers=headers, json=payload)
    assert dup.status_code == 409
    assert dup.json()["code"] == "idempotency_in_progress"

    release.set()
    first = await asyncio.wait_for(first_task, timeout=10)
    assert first.status_code == 200, first.text
    assert handler.await_count == 1

    # Post-completion replay returns exact original response without re-executing.
    replay = await client.post(f"/threads/{tid}/resume", headers=headers, json=payload)
    assert replay.status_code == 200 and replay.json() == first.json()
    assert handler.await_count == 1

    async with setup_and_teardown_db() as s:
        thread = await s.get(Thread, tid)
        rec = await s.scalar(select(IdempotencyKey).where(IdempotencyKey.thread_id == tid))
        assert (thread.status, thread.execution_outcome) == ("idle", "completed")
        assert rec.status == "completed" and rec.run_id == run_id and rec.completed_at is not None


async def test_rev_d08_historical_resume_replay_after_subsequent_run(
    setup_and_teardown_db, client, monkeypatch
):
    from dataclasses import replace
    from unittest.mock import AsyncMock
    from uuid import UUID
    from app.agents import execution
    from app.agents.graph import compile_agent_graph
    from app.api.routes import threads
    from app.auth.tokens import create_access_token
    from app.checkpointer.postgres_saver import get_checkpointer
    from app.core.config import settings
    from app.llm.models import LLMResponse, ToolCall as LLMToolCall, Usage

    async with setup_and_teardown_db() as s:
        user = User(email=f"{uuid4()}@example.test", password_hash="test", is_owner=True)
        s.add(user)
        await s.flush()
        agent = Agent(user_id=user.id, name="Test", instructions="Test", allowed_tools=["send_email"])
        s.add(agent)
        await s.flush()
        thread = Thread(user_id=user.id, agent_id=agent.id)
        s.add(thread)
        await s.commit()
        owner, tid = user.id, thread.id

    first_gw = AsyncMock()
    first_gw.chat.return_value = LLMResponse(
        content="",
        tool_calls=[LLMToolCall(id="c1", name="send_email", arguments={"to": "a@example.test", "subject": "S", "body": "B"})],
        model="mock",
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "checkpoint_auto_setup", False)

    cp = get_checkpointer()
    await cp.setup()
    try:
        graph = compile_agent_graph(cp.saver, gateway=first_gw, model="mock")
        async with setup_and_teardown_db() as s:
            invoked = await execution.invoke_thread(
                s, thread_id=tid, user_id=owner, message="Send", graph=graph,
            )
    finally:
        await cp.close()

    run1_id = UUID(invoked["run_id"])
    aid = UUID(invoked["approval_ids"][0])
    handler = AsyncMock(return_value={"status": "mocked", "to": "a@example.test", "subject": "S"})
    orig_get_tool = execution.get_tool
    monkeypatch.setattr(
        execution, "get_tool",
        lambda name: replace(orig_get_tool(name), handler=handler) if name == "send_email" else orig_get_tool(name),
    )

    auth_headers = {"Authorization": f"Bearer {create_access_token(owner)}"}
    resume_headers = {**auth_headers, "Idempotency-Key": str(uuid4())}
    resume_payload = {"run_id": str(run1_id), "approval_ids": [str(aid)], "decision": True}

    resumed = await client.post(f"/threads/{tid}/resume", headers=resume_headers, json=resume_payload)
    assert resumed.status_code == 200, resumed.text
    assert handler.await_count == 1

    # Execute a subsequent conversation run (Run 2).
    followup_gw = AsyncMock()
    followup_gw.chat.return_value = LLMResponse(
        content="Follow-up done",
        model="mock",
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
    monkeypatch.setattr(settings, "llm_model", "mock")
    monkeypatch.setattr(threads, "AnthropicAdapter", lambda **_: followup_gw)
    monkeypatch.setattr(threads, "metered_chat", lambda **kw: followup_gw.chat(kw["request"]))

    t2 = await client.post(f"/threads/{tid}/invoke", headers=auth_headers, json={"message": "Thanks!"})
    assert t2.status_code == 200, t2.text
    run2_id = UUID(t2.json()["run_id"])
    assert run2_id != run1_id
    assert followup_gw.chat.await_count == 1

    # Replay Run 1's resume request after Run 2 has completed.
    replay = await client.post(f"/threads/{tid}/resume", headers=resume_headers, json=resume_payload)
    assert replay.status_code == 200
    assert replay.json() == resumed.json()
    assert handler.await_count == 1
    assert followup_gw.chat.await_count == 1

    # Newer run state remains completely untouched.
    async with setup_and_teardown_db() as s:
        thread = await s.get(Thread, tid)
        assert thread.run_id == run2_id
        assert (thread.status, thread.execution_outcome) == ("idle", "completed")

    # Changed payload with Run 1's key still returns 409 idempotency_conflict.
    conflict = await client.post(
        f"/threads/{tid}/resume", headers=resume_headers, json={**resume_payload, "decision": False}
    )
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "idempotency_conflict"
    assert handler.await_count == 1
    assert followup_gw.chat.await_count == 1
