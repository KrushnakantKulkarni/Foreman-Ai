import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import select

from app.agents import execution
from app.agents.graph import compile_agent_graph
from app.api.routes import threads
from app.auth.tokens import create_access_token
from app.checkpointer.postgres_saver import get_checkpointer
from app.core import rate_limiter
from app.core.config import settings
from app.db.models import Agent, Approval, IdempotencyKey, Thread, User
from app.db.repository import ThreadRepository
from app.llm.models import LLMResponse, Usage
from tests.integration.test_expired_approvals import _interrupted_pg_thread

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def owned(db_session):
    user = User(email=f"{uuid4()}@example.test", password_hash="test", is_owner=True)
    db_session.add(user)
    await db_session.flush()
    agent = Agent(user_id=user.id, name="Test", instructions="Test", allowed_tools=[])
    db_session.add(agent)
    await db_session.flush()
    thread = Thread(user_id=user.id, agent_id=agent.id)
    db_session.add(thread)
    await db_session.commit()
    return user.id, thread.id


@pytest.mark.parametrize("mode,code", [("failure", "execution_failed"),
    ("timeout", "execution_timeout"), ("cancel", "execution_cancelled")])
async def test_durable_failures_and_conservative_recovery(owned, setup_and_teardown_db, client, monkeypatch, mode, code):
    owner, tid = owned
    entered = asyncio.Event()
    async def provider(request):
        entered.set()
        if mode == "failure":
            raise RuntimeError("secret provider detail")
        await asyncio.Event().wait()
    gateway = AsyncMock()
    gateway.chat.side_effect = provider
    graph = compile_agent_graph(InMemorySaver(), gateway=gateway, model="mock")
    cp = SimpleNamespace(setup=AsyncMock(), close=AsyncMock(), saver=None)
    monkeypatch.setattr(threads, "get_checkpointer", lambda: cp)
    monkeypatch.setattr(threads, "compile_agent_graph", lambda *_, **__: graph)
    timer = None
    if mode == "timeout":
        from tests.integration.test_human_approval import _staged_execution_timeout

        timer = _staged_execution_timeout(monkeypatch)
    else:
        monkeypatch.setattr(execution, "EXECUTION_TIMEOUT_SECONDS", 10)
    headers = {"Authorization": f"Bearer {create_access_token(owner)}"}
    async with setup_and_teardown_db() as session:
        task = asyncio.create_task(execution.invoke_thread(session, thread_id=tid, user_id=owner, message="Hello", graph=graph))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            if mode != "failure":
                async with setup_and_teardown_db() as other:
                    active = await other.get(Thread, tid)
                    assert active.status == "running"
                    run_id = active.run_id
                response = await client.post(f"/threads/{tid}/recover", headers=headers, json={"run_id": str(run_id)})
                assert response.status_code == 409
            if timer is not None:
                timer.reschedule(asyncio.get_running_loop().time())
            if mode == "cancel":
                task.cancel()
            with pytest.raises((RuntimeError, TimeoutError, asyncio.CancelledError)):
                await task
            if timer is not None:
                assert timer.expired()
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    # Read with a fresh session, as after restart.
    async with setup_and_teardown_db() as other:
        row = await other.get(Thread, tid)
        assert (row.status, row.execution_outcome, row.execution_error_code) == ("blocked", "failed", code)
        run_id = row.run_id
    response = await client.get(f"/threads/{tid}", headers=headers)
    assert response.json()["execution_error_code"] == code
    assert "secret provider" not in response.text
    snapshot = await graph.aget_state({"configurable": {"thread_id": str(tid)}})
    response = await client.post(f"/threads/{tid}/recover", headers=headers, json={"run_id": str(run_id)})
    assert response.status_code == 409
    assert await graph.aget_state({"configurable": {"thread_id": str(tid)}}) == snapshot


async def test_run_scoped_transitions_and_safe_recovery(owned, setup_and_teardown_db, client, monkeypatch):
    owner, tid = owned
    async with setup_and_teardown_db() as session:
        other_tenant = User(email=f"{uuid4()}@example.test", password_hash="test", is_owner=True)
        session.add(other_tenant)
        await session.commit()
        other_id = other_tenant.id

    gateway = AsyncMock()
    gateway.chat.return_value = LLMResponse(
        content="Done", model="mock",
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    monkeypatch.setattr(settings, "checkpoint_auto_setup", False)
    cp = get_checkpointer()
    await cp.setup()
    try:
        graph = compile_agent_graph(cp.saver, gateway=gateway, model="mock")
        async with setup_and_teardown_db() as session:
            result = await execution.invoke_thread(
                session, thread_id=tid, user_id=owner, message="Hello", graph=graph,
            )
            run_id = result["run_id"]
    finally:
        await cp.close()

    from uuid import UUID
    run_uuid = UUID(run_id)
    repo = ThreadRepository()
    async with setup_and_teardown_db() as session:
        assert await repo.compare_and_set_status(
            session, id=tid, user_id=owner, run_id=run_uuid,
            expected_status="idle", new_status="running", outcome="running",
        )
        await session.commit()
    async with setup_and_teardown_db() as session:
        assert not await repo.compare_and_set_status(
            session, id=tid, user_id=owner, run_id=uuid4(),
            expected_status="running", new_status="idle",
        )
        assert await repo.compare_and_set_status(
            session, id=tid, user_id=owner, run_id=run_uuid,
            expected_status="running", new_status="blocked",
            outcome="failed", error_code="execution_failed",
        )
        await session.commit()

    headers = {"Authorization": f"Bearer {create_access_token(owner)}"}
    stranger = {"Authorization": f"Bearer {create_access_token(other_id)}"}
    url = f"/threads/{tid}/recover"

    # Real second authenticated tenant must be rejected with 404.
    assert (await client.post(url, headers=stranger, json={"run_id": run_id})).status_code == 404
    # Wrong run_id must be rejected with 409.
    assert (await client.post(url, headers=headers, json={"run_id": str(uuid4())})).status_code == 409

    # Recovery uses real persistent PostgreSQL checkpointer (no monkeypatch).
    response = await client.post(url, headers=headers, json={"run_id": run_id})
    assert response.status_code == 200
    assert response.json()["status"] == "idle"
    assert response.json()["execution_outcome"] == "failed"
    assert response.json()["execution_error_code"] == "execution_failed"

    cp2 = get_checkpointer()
    await cp2.setup()
    try:
        persisted = await compile_agent_graph(cp2.saver).aget_state(
            {"configurable": {"thread_id": str(tid)}}
        )
        assert persisted.values["run_id"] == run_id
        assert len(persisted.values["messages"]) == 2
    finally:
        await cp2.close()


async def test_nested_invoke_timeout_classified_as_timeout(owned, setup_and_teardown_db, client, monkeypatch):
    owner, tid = owned
    async def slow_provider(request):
        async with setup_and_teardown_db() as observer:
            running = await observer.get(Thread, tid)
            assert running.user_id == owner
            assert running.status == "running" and running.run_id is not None
        deadline = rate_limiter.active_timeout.get()
        assert deadline is not None
        deadline.reschedule(asyncio.get_running_loop().time())
        await asyncio.sleep(0)
        pytest.fail("The active invoke deadline did not cancel execution")
    gateway = AsyncMock()
    gateway.chat.side_effect = slow_provider
    graph = compile_agent_graph(InMemorySaver(), gateway=gateway, model="mock")
    cp = SimpleNamespace(setup=AsyncMock(), close=AsyncMock(), saver=None)
    monkeypatch.setattr(threads, "get_checkpointer", lambda: cp)
    monkeypatch.setattr(threads, "compile_agent_graph", lambda *_, **__: graph)
    monkeypatch.setattr(threads, "OpenAIAdapter", lambda **_: gateway)
    monkeypatch.setattr(threads, "metered_chat", lambda **kw: gateway.chat(kw["request"]))
    monkeypatch.setattr(settings, "openai_api_key", "test-key")
    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "llm_model", "mock")
    headers = {"Authorization": f"Bearer {create_access_token(owner)}"}
    response = await asyncio.wait_for(
        client.post(f"/threads/{tid}/invoke", headers=headers, json={"message": "Hello"}),
        timeout=5,
    )
    gateway.chat.assert_awaited_once()
    cp.setup.assert_awaited_once()
    cp.close.assert_awaited_once()
    assert response.status_code == 504
    assert response.json()["code"] == "invoke_timeout"
    async with setup_and_teardown_db() as session:
        row = await session.get(Thread, tid)
        assert (row.status, row.execution_outcome, row.execution_error_code) == ("blocked", "failed", "execution_timeout")


async def _expire_resume_deadline(*_):
    deadline = rate_limiter.active_timeout.get()
    assert deadline is not None
    deadline.reschedule(asyncio.get_running_loop().time())
    await asyncio.sleep(0)  # Deliver the route's cancellation at this boundary.
    pytest.fail("The active resume deadline did not cancel the request")


async def test_resume_http_timeout_returns_504(db_session, setup_and_teardown_db, client, monkeypatch):
    owner, tid, run_id, approval_ids = await _interrupted_pg_thread(db_session, monkeypatch)

    async def timeout_after_claim(**_):
        async with setup_and_teardown_db() as observer:
            thread = await observer.get(Thread, tid)
            approval = await observer.get(Approval, approval_ids[0])
            assert (thread.run_id, thread.status) == (run_id, "running")
            assert approval.status == "approved" and approval.execution_started_at is not None
            assert approval.executed_at is None
        await _expire_resume_deadline()

    tool_execution = AsyncMock(side_effect=timeout_after_claim)
    monkeypatch.setattr(execution, "execute_audited", tool_execution)
    headers = {"Authorization": f"Bearer {create_access_token(owner)}"}
    response = await client.post(
        f"/threads/{tid}/resume", headers=headers,
        json={"run_id": str(run_id), "approval_ids": [str(approval_ids[0])], "decision": True},
    )
    tool_execution.assert_awaited_once()
    assert response.status_code == 504
    assert response.json()["code"] == "resume_timeout"
    async with setup_and_teardown_db() as session:
        row = await session.get(Thread, tid)
        assert row.run_id == run_id
        assert (row.status, row.execution_outcome, row.execution_error_code) == ("blocked", "outcome_unknown", "execution_timeout")
        approval = await session.get(Approval, approval_ids[0])
        assert approval.execution_started_at is not None and approval.executed_at is None


async def test_resume_http_timeout_before_claim(db_session, setup_and_teardown_db, client, monkeypatch):
    owner, tid, run_id, approval_ids = await _interrupted_pg_thread(db_session, monkeypatch)
    admission = AsyncMock(side_effect=_expire_resume_deadline)
    monkeypatch.setattr(threads, "require_demo_access", admission)
    cp = SimpleNamespace(setup=AsyncMock(), close=AsyncMock(), saver=None)
    factory = Mock(return_value=cp)
    monkeypatch.setattr(threads, "get_checkpointer", factory)
    headers = {"Authorization": f"Bearer {create_access_token(owner)}", "Idempotency-Key": str(uuid4())}
    response = await client.post(
        f"/threads/{tid}/resume", headers=headers,
        json={"run_id": str(run_id), "approval_ids": [str(approval_ids[0])], "decision": True},
    )
    admission.assert_awaited_once()
    factory.assert_not_called()
    cp.setup.assert_not_awaited()
    cp.close.assert_not_awaited()
    assert response.status_code == 504
    assert response.json()["code"] == "resume_timeout"
    async with setup_and_teardown_db() as session:
        row = await session.get(Thread, tid)
        assert (row.run_id, row.status, row.execution_outcome, row.execution_error_code) == (
            run_id, "waiting_approval", "waiting_approval", None,
        )
        approval = await session.get(Approval, approval_ids[0])
        assert (approval.run_id, approval.status, approval.decided_at) == (run_id, "pending", None)
        assert approval.execution_started_at is None and approval.executed_at is None
        assert await session.scalar(select(IdempotencyKey.key_hash).where(IdempotencyKey.thread_id == tid)) is None


async def test_interrupted_cleanup_fails_closed(owned, setup_and_teardown_db, client, monkeypatch):
    owner, tid = owned
    async def failing_provider(request):
        raise RuntimeError("boom")
    gateway = AsyncMock()
    gateway.chat.side_effect = failing_provider
    graph = compile_agent_graph(InMemorySaver(), gateway=gateway, model="mock")
    original_cas = ThreadRepository.compare_and_set_status

    async def interrupted_cas(self, *args, **kwargs):
        if kwargs.get("new_status") == "blocked":
            raise asyncio.CancelledError()
        return await original_cas(self, *args, **kwargs)

    monkeypatch.setattr(ThreadRepository, "compare_and_set_status", interrupted_cas)
    async with setup_and_teardown_db() as session:
        with pytest.raises(RuntimeError, match="boom"):
            await execution.invoke_thread(session, thread_id=tid, user_id=owner, message="Hello", graph=graph)
    async with setup_and_teardown_db() as session:
        row = await session.get(Thread, tid)
        assert row.status == "running"
        run_id = row.run_id
    headers = {"Authorization": f"Bearer {create_access_token(owner)}"}
    assert (await client.post(f"/threads/{tid}/recover", headers=headers, json={"run_id": str(run_id)})).status_code == 409

async def test_unique_runs_and_durable_completion(owned, setup_and_teardown_db):
    owner, tid = owned
    gateway = AsyncMock()
    gateway.chat.return_value = LLMResponse(content="Done", model="mock", usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2))
    graph = compile_agent_graph(InMemorySaver(), gateway=gateway, model="mock")
    runs = []
    for message in ("One", "Two"):
        async with setup_and_teardown_db() as session:
            result = await execution.invoke_thread(session, thread_id=tid, user_id=owner, message=message, graph=graph)
            runs.append(result["run_id"])
        async with setup_and_teardown_db() as session:
            row = await session.get(Thread, tid)
            assert (row.status, row.execution_outcome, row.execution_error_code) == ("idle", "completed", None)
            assert str(row.run_id) == runs[-1]
    assert runs[0] != runs[1]
    snapshot = await graph.aget_state({"configurable": {"thread_id": str(tid)}})
    assert len(snapshot.values["messages"]) == 4


async def test_additive_migration_preserves_thread(owned, db_session):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text
    owner, tid = owned
    await db_session.execute(text("ALTER TABLE threads DROP COLUMN execution_outcome, DROP COLUMN execution_error_code"))
    connection = await db_session.connection()
    import runpy
    migration = runpy.run_path("alembic/versions/b004a_execution_outcome.py")
    def upgrade(conn):
        with Operations.context(MigrationContext.configure(conn)):
            migration["upgrade"]()
    await connection.run_sync(upgrade)
    assert await db_session.scalar(text("SELECT user_id FROM threads WHERE id=:id"), {"id": tid}) == owner
    assert await db_session.scalar(text("SELECT execution_outcome FROM threads WHERE id=:id"), {"id": tid}) is None
    await db_session.commit()
