import datetime as demo_datetime
import asyncio
import uuid
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import func, select

from app.agents.execution import (
    invoke_thread,
    resume_interrupted_graph,
)
from app.agents.graph import compile_agent_graph
from app.checkpointer.postgres_saver import setup_checkpointer
from app.db.models import Agent, Approval, Thread, ToolCall, User
from app.db.repository import ApprovalRepository, ThreadRepository
from app.llm.gateway import LLMGateway
from app.llm.models import LLMResponse, ToolCall as LLMToolCall, Usage


thread_repo = ThreadRepository()
approval_repo = ApprovalRepository()


@pytest_asyncio.fixture
async def owned_thread(setup_and_teardown_db, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    factory = setup_and_teardown_db

    async with factory() as session:
        user = User(
            is_demo=True,
            demo_expires_at=(demo_datetime.datetime.now(demo_datetime.timezone.utc) + demo_datetime.timedelta(hours=24)),
            email=f"{uuid.uuid4()}@example.test",
            password_hash="test-only",
        )
        session.add(user)
        await session.flush()

        agent = Agent(
            user_id=user.id,
            name="Approval test agent",
            instructions="Test only",
            allowed_tools=["send_email"],
        )
        session.add(agent)
        await session.flush()

        thread = Thread(
            user_id=user.id,
            agent_id=agent.id,
            status="idle",
        )
        session.add(thread)
        await session.flush()

        ids = (user.id, thread.id)
        await session.commit()

    return ids


@pytest.fixture
def proposal():
    return [{
        "id": "email-call-1",
        "name": "send_email",
        "arguments": {
            "to": "recipient@example.test",
            "subject": "Test",
            "body": "Test only",
        },
    }]


@pytest.fixture
def gateway(proposal):
    mock = AsyncMock(spec=LLMGateway)
    call = proposal[0]

    mock.chat.return_value = LLMResponse(
        content="Approval required",
        model="mock-model",
        usage=Usage(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
        ),
        tool_calls=[
            LLMToolCall(
                id=call["id"],
                name=call["name"],
                arguments=call["arguments"],
            )
        ],
    )
    return mock


@pytest.mark.asyncio
async def test_concurrent_thread_acquisition(
    setup_and_teardown_db,
    owned_thread,
):
    factory = setup_and_teardown_db
    user_id, thread_id = owned_thread

    async def acquire():
        async with factory() as session:
            acquired = await thread_repo.acquire(
                session,
                id=thread_id,
                user_id=user_id,
            )
            await session.commit()
            return acquired

    results = await asyncio.wait_for(
        asyncio.gather(acquire(), acquire()),
        timeout=10,
    )

    assert sorted(results) == [False, True]

    async with factory() as session:
        thread = await thread_repo.get_by_id(
            session,
            id=thread_id,
            user_id=user_id,
        )
        assert thread.status == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "busy_status",
    ["running", "waiting_approval"],
)
async def test_busy_thread_returns_409(
    setup_and_teardown_db,
    owned_thread,
    busy_status,
):
    user_id, thread_id = owned_thread
    graph = AsyncMock()

    async with setup_and_teardown_db() as session:
        assert await thread_repo.compare_and_set_status(
            session,
            id=thread_id,
            user_id=user_id,
            expected_status="idle",
            new_status=busy_status,
        )
        await session.commit()

        with pytest.raises(HTTPException) as exc:
            await invoke_thread(
                session,
                thread_id=thread_id,
                user_id=user_id,
                message="Test",
                graph=graph,
            )

        assert exc.value.status_code == 409
        assert exc.value.detail["code"] == "thread_busy"
        graph.ainvoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_foreign_thread_is_rejected(
    setup_and_teardown_db,
    owned_thread,
    proposal,
):
    user_id, thread_id = owned_thread
    foreign_user = uuid.uuid4()
    graph = AsyncMock()

    async with setup_and_teardown_db() as session:
        assert not await thread_repo.acquire(
            session,
            id=thread_id,
            user_id=foreign_user,
        )

        with pytest.raises(HTTPException) as exc:
            await invoke_thread(
                session,
                thread_id=thread_id,
                user_id=foreign_user,
                message="Test",
                graph=graph,
            )

        assert exc.value.status_code == 404

        with pytest.raises(LookupError):
            await approval_repo.record_interruption(
                session,
                thread_id=thread_id,
                user_id=foreign_user,
                interrupt_id="foreign-interrupt",
                tool_calls=proposal,
            )

        await session.rollback()

        thread = await thread_repo.get_by_id(
            session,
            id=thread_id,
            user_id=user_id,
        )
        assert thread.status == "idle"
        graph.ainvoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_approval_persistence_is_replay_safe(
    setup_and_teardown_db,
    owned_thread,
    proposal,
):
    user_id, thread_id = owned_thread

    async with setup_and_teardown_db() as session:
        assert await thread_repo.acquire(
            session,
            id=thread_id,
            user_id=user_id,
        )
        await session.commit()

        first = await approval_repo.record_interruption(
            session,
            thread_id=thread_id,
            user_id=user_id,
            interrupt_id="replay-test",
            tool_calls=proposal,
        )
        await session.commit()

        second = await approval_repo.record_interruption(
            session,
            thread_id=thread_id,
            user_id=user_id,
            interrupt_id="replay-test",
            tool_calls=proposal,
        )
        await session.commit()

        assert first == second
        assert len(first) == 1

        for model in (Approval, ToolCall):
            count = await session.scalar(
                select(func.count())
                .select_from(model)
                .where(model.thread_id == thread_id)
            )
            assert count == 1


@pytest.mark.asyncio
async def test_approval_transaction_rollback(
    setup_and_teardown_db,
    owned_thread,
    proposal,
):
    user_id, thread_id = owned_thread

    async with setup_and_teardown_db() as session:
        assert await thread_repo.acquire(
            session,
            id=thread_id,
            user_id=user_id,
        )
        await session.commit()

        await approval_repo.record_interruption(
            session,
            thread_id=thread_id,
            user_id=user_id,
            interrupt_id="rollback-test",
            tool_calls=proposal,
        )

        await session.rollback()

    async with setup_and_teardown_db() as session:
        thread = await thread_repo.get_by_id(
            session,
            id=thread_id,
            user_id=user_id,
        )
        assert thread.status == "running"

        for model in (Approval, ToolCall):
            count = await session.scalar(
                select(func.count())
                .select_from(model)
                .where(model.thread_id == thread_id)
            )
            assert count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [True, False])
async def test_postgres_interrupt_and_resume(
    setup_and_teardown_db,
    owned_thread,
    gateway,
    proposal,
    decision,
):
    user_id, thread_id = owned_thread
    executor = AsyncMock()

    checkpointer = await setup_checkpointer()

    try:
        graph = compile_agent_graph(
            checkpointer.saver,
            gateway=gateway,
            model="mock-model",
            executor=executor,
        )

        async with setup_and_teardown_db() as session:
            result = await invoke_thread(
                session,
                thread_id=thread_id,
                user_id=user_id,
                message="Send an email",
                graph=graph,
            )

            assert result["status"] == "waiting_approval"
            assert len(result["approval_ids"]) == 1

            thread = await thread_repo.get_by_id(
                session,
                id=thread_id,
                user_id=user_id,
            )
            assert thread.status == "waiting_approval"

            approval = await session.scalar(
                select(Approval).where(
                    Approval.thread_id == thread_id,
                    Approval.user_id == user_id,
                )
            )

            assert approval is not None
            assert approval.status == "pending"
            assert approval.expires_at > approval.created_at
            assert approval.decided_at is None
            assert approval.executed_at is None

            call = await session.get(
                ToolCall,
                approval.tool_call_id,
            )

            assert call.tool_name == "send_email"
            assert call.arguments == proposal[0]["arguments"]
            assert call.result is None

    finally:
        await checkpointer.close()

    restored = await setup_checkpointer()

    try:
        graph = compile_agent_graph(
            restored.saver,
            gateway=gateway,
            model="mock-model",
            executor=executor,
        )

        snapshot = await graph.aget_state({
            "configurable": {
                "thread_id": str(thread_id),
            }
        })

        interruptions = [
            interruption
            for task in snapshot.tasks
            for interruption in task.interrupts
        ]

        assert len(interruptions) == 1
        assert interruptions[0].value["tool_calls"] == proposal

        result = await resume_interrupted_graph(
            graph=graph,
            thread_id=thread_id,
            decision=decision,
        )

        assert result["approval_decision"] is decision
        assert result["iteration_count"] == 1

        gateway.chat.assert_awaited_once()
        executor.execute.assert_not_awaited()

    finally:
        await restored.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "thread_status, expected_status, expected_code",
    [
        ("running", 409, "thread_busy"),
        ("waiting_approval", 409, "thread_busy"),
        ("idle", 503, "llm_not_configured"),
    ],
)
async def test_invoke_http_status(
    owned_thread,
    client,
    monkeypatch,
    thread_status,
    expected_status,
    expected_code,
):
    from app.main import app
    from app.api.deps import get_current_user
    from app.core.config import settings
    from app.db.session import AsyncSessionLocal
    from app.db.models import Thread

    monkeypatch.setattr(settings, "anthropic_api_key", None)
    monkeypatch.setattr(settings, "llm_model", None)

    user_id, thread_id = owned_thread

    async with AsyncSessionLocal() as session:
        thread = await session.get(Thread, thread_id)
        thread.status = thread_status
        user_id = thread.user_id
        thread_id = thread.id
        await session.commit()

    app.dependency_overrides[get_current_user] = lambda: user_id

    try:
        response = await client.post(
            f"/threads/{thread_id}/invoke",
            json={"message": "Send an email"},
        )

        assert response.status_code == expected_status
        assert response.json()["code"] == expected_code

        async with AsyncSessionLocal() as session:
            thread = await session.get(Thread, thread_id)
            assert thread.status == thread_status

    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_invoke_requires_authentication(client, owned_thread):
    _, thread_id = owned_thread

    response = await client.post(
        f"/threads/{thread_id}/invoke",
        json={"message": "Hello"},
    )

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_invoke_rejects_foreign_owner(client, owned_thread):
    from app.main import app
    from app.api.deps import get_current_user

    _, thread_id = owned_thread

    app.dependency_overrides[get_current_user] = lambda: uuid.uuid4()

    try:
        response = await client.post(
            f"/threads/{thread_id}/invoke",
            json={"message": "Hello"},
        )

        assert response.status_code == 404
        assert response.json()["code"] == "thread_not_found"

    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_invoke_rejects_client_tool_override(client, owned_thread):
    from app.main import app
    from app.api.deps import get_current_user

    user_id, thread_id = owned_thread

    app.dependency_overrides[get_current_user] = lambda: user_id

    try:
        response = await client.post(
            f"/threads/{thread_id}/invoke",
            json={
                "message": "Hello",
                "allowed_tools": ["send_email"],
            },
        )

        assert response.status_code == 422

    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_invoke_http_success(
    client,
    owned_thread,
    monkeypatch,
):
    from unittest.mock import AsyncMock

    from app.main import app
    from app.api.deps import get_current_user
    from app.api.routes import threads
    from app.core.config import settings
    from app.db.session import AsyncSessionLocal
    from app.db.models import Thread
    from app.llm.gateway import LLMGateway
    from app.llm.models import LLMResponse, Usage

    user_id, thread_id = owned_thread

    gateway = AsyncMock(spec=LLMGateway)

    gateway.chat.return_value = LLMResponse(
        content="Hello from Foreman",
        model="mock-model",
        usage=Usage(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
        ),
    )

    monkeypatch.setattr(settings, "anthropic_api_key", "test-only")
    monkeypatch.setattr(settings, "llm_model", "mock-model")

    monkeypatch.setattr(
        threads,
        "AnthropicAdapter",
        lambda **kwargs: gateway,
    )

    app.dependency_overrides[get_current_user] = lambda: user_id

    try:
        response = await client.post(
            f"/threads/{thread_id}/invoke",
            json={"message": "Hello"},
        )

        assert response.status_code == 200
        assert response.json() == {
            "thread_id": str(thread_id),
            "status": "idle",
            "run_id": str(uuid.UUID(response.json()["run_id"])),
            "assistant_response": "Hello from Foreman",
        }

        gateway.chat.assert_awaited_once()

        async with AsyncSessionLocal() as session:
            thread = await session.get(Thread, thread_id)
            assert thread.status == "idle"

    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest_asyncio.fixture
async def interrupted_thread(
    setup_and_teardown_db,
    owned_thread,
    gateway,
):
    user_id, thread_id = owned_thread
    executor = AsyncMock()
    checkpointer = await setup_checkpointer()

    try:
        graph = compile_agent_graph(
            checkpointer.saver,
            gateway=gateway,
            model="mock-model",
            executor=executor,
        )

        async with setup_and_teardown_db() as session:
            result = await invoke_thread(
                session,
                thread_id=thread_id,
                user_id=user_id,
                message="Send an email",
                graph=graph,
            )

            assert result["status"] == "waiting_approval"
            assert len(result["approval_ids"]) == 1

        identity = {
            "run_id": uuid.UUID(result["run_id"]),
            "approval_ids": [
                uuid.UUID(value)
                for value in result["approval_ids"]
            ],
        }

        yield graph, executor, identity

    finally:
        await checkpointer.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [True, False])
async def test_authorized_resume(
    setup_and_teardown_db,
    owned_thread,
    interrupted_thread,
    gateway,
    decision,
):
    from app.agents.execution import resume_thread

    user_id, thread_id = owned_thread
    graph, executor, identity = interrupted_thread

    async with setup_and_teardown_db() as session:
        result = await resume_thread(
            session,
            **identity,
            thread_id=thread_id,
            user_id=user_id,
            decision=decision,
            graph=graph,
        )

        assert result == {
            "run_id": str(identity["run_id"]),
            "thread_id": str(thread_id),
            "status": "idle",
            "approval_decision": decision,
            "email_deliveries": [{
                "approval_id": str(identity["approval_ids"][0]),
                "delivery_mode": "simulated",
                "delivery_outcome": "simulated" if decision else "rejected",
            }],
        }

        approval = await session.scalar(
            select(Approval).where(
                Approval.thread_id == thread_id,
                Approval.user_id == user_id,
            )
        )

        assert approval.status == (
            "approved" if decision else "rejected"
        )
        assert approval.decided_at is not None
        assert (approval.executed_at is not None) is decision
        assert (approval.execution_started_at is not None) is decision
        assert approval.run_id == identity["run_id"]

        thread = await session.get(Thread, thread_id)
        assert thread.status == "idle"

        call = await session.get(
            ToolCall,
            approval.tool_call_id,
        )
        if decision:
            assert call.result == {
                "status": "mocked",
                "to": call.arguments["to"],
                "subject": call.arguments["subject"],
            }
        else:
            assert call.result is None

    snapshot = await graph.aget_state({
        "configurable": {"thread_id": str(thread_id)}
    })

    assert snapshot.next == ()
    assert snapshot.values["approval_decision"] is decision
    assert snapshot.values["iteration_count"] == 1

    gateway.chat.assert_awaited_once()
    executor.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario, expected_status",
    [
        ("expired", 409),
        ("foreign_owner", 404),
        ("modified_arguments", 409),
        ("revoked_permission", 409),
        ("stale_run", 409),
        ("wrong_approval", 409),
        ("duplicate_approval_ids", 409),
        ("legacy_approval", 409),
        ("approval_run_mismatch", 409),

    ],
)
async def test_resume_security_rejection(
    setup_and_teardown_db,
    owned_thread,
    interrupted_thread,
    gateway,
    scenario,
    expected_status,
):
    from datetime import datetime, timedelta, timezone
    from app.agents.execution import resume_thread

    user_id, thread_id = owned_thread
    graph, executor, identity = interrupted_thread

    async with setup_and_teardown_db() as session:
        approval = await session.scalar(
            select(Approval).where(
                Approval.thread_id == thread_id,
                Approval.user_id == user_id,
            )
        )

        if scenario == "expired":
            approval.expires_at = (
                datetime.now(timezone.utc)
                - timedelta(minutes=1)
            )

        elif scenario == "modified_arguments":
            call = await session.get(
                ToolCall,
                approval.tool_call_id,
            )
            call.arguments = {
                **call.arguments,
                "to": "modified@example.test",
            }

        elif scenario == "revoked_permission":
            thread = await session.get(Thread, thread_id)
            agent = await session.get(Agent, thread.agent_id)
            agent.allowed_tools = []

        elif scenario == "legacy_approval":
            approval.run_id = None

        elif scenario == "approval_run_mismatch":
            approval.run_id = uuid.uuid4()

        await session.commit()

    identity = dict(identity)

    if scenario == "stale_run":
        identity["run_id"] = uuid.uuid4()

    elif scenario == "wrong_approval":
        identity["approval_ids"] = [uuid.uuid4()]

    elif scenario == "duplicate_approval_ids":
        identity["approval_ids"] = identity["approval_ids"] * 2

    requesting_user = (
        uuid.uuid4()
        if scenario == "foreign_owner"
        else user_id
    )

    async with setup_and_teardown_db() as session:
        with pytest.raises(HTTPException) as exc:
            await resume_thread(
                session,
                **identity,
                thread_id=thread_id,
                user_id=requesting_user,
                decision=True,
                graph=graph,
            )

        assert exc.value.status_code == expected_status

    async with setup_and_teardown_db() as session:
        thread = await session.get(Thread, thread_id)
        assert thread.status == "waiting_approval"

        approval = await session.scalar(
            select(Approval).where(
                Approval.thread_id == thread_id,
                Approval.user_id == user_id,
            )
        )

        assert approval.status == "pending"
        assert approval.decided_at is None
        assert approval.executed_at is None
        assert approval.execution_started_at is None

        call = await session.get(ToolCall, approval.tool_call_id)
        assert call.result is None

    snapshot = await graph.aget_state({
        "configurable": {"thread_id": str(thread_id)}
    })

    assert snapshot.next == ("approval",)
    assert "approval_decision" not in snapshot.values

    gateway.chat.assert_awaited_once()
    executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_duplicate_resume_is_rejected(
    setup_and_teardown_db,
    owned_thread,
    interrupted_thread,
    gateway,
):
    from app.agents.execution import resume_thread

    user_id, thread_id = owned_thread
    graph, executor, identity = interrupted_thread

    async with setup_and_teardown_db() as session:
        await resume_thread(
            session,
            **identity,
            thread_id=thread_id,
            user_id=user_id,
            decision=True,
            graph=graph,
        )

    async with setup_and_teardown_db() as session:
        with pytest.raises(HTTPException) as exc:
            await resume_thread(
                session,
                **identity,
                thread_id=thread_id,
                user_id=user_id,
                decision=False,
                graph=graph,
            )

        assert exc.value.status_code == 409

    async with setup_and_teardown_db() as session:
        approval = await session.scalar(
            select(Approval).where(
                Approval.thread_id == thread_id,
                Approval.user_id == user_id,
            )
        )

        assert approval.status == "approved"
        assert approval.executed_at is not None
        assert approval.execution_started_at is not None

        thread = await session.get(Thread, thread_id)
        assert thread.status == "idle"

    gateway.chat.assert_awaited_once()
    executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_resume(
    setup_and_teardown_db,
    owned_thread,
    interrupted_thread,
    gateway,
):
    from app.agents.execution import resume_thread

    user_id, thread_id = owned_thread
    graph, executor, identity = interrupted_thread

    async def attempt(decision):
        async with setup_and_teardown_db() as session:
            try:
                result = await resume_thread(
                    session,
                    **identity,
                    thread_id=thread_id,
                    user_id=user_id,
                    decision=decision,
                    graph=graph,
                )
                return 200, result["approval_decision"]

            except HTTPException as exc:
                return exc.status_code, None

    results = await asyncio.wait_for(
        asyncio.gather(
            attempt(True),
            attempt(False),
        ),
        timeout=15,
    )

    assert sorted(status for status, _ in results) == [
        200, 409
    ]

    winning_decision = next(
        decision
        for status, decision in results
        if status == 200
    )

    async with setup_and_teardown_db() as session:
        thread = await session.get(Thread, thread_id)
        assert thread.status == "idle"

        approval = await session.scalar(
            select(Approval).where(
                Approval.thread_id == thread_id,
                Approval.user_id == user_id,
            )
        )

        assert approval.status == (
            "approved" if winning_decision else "rejected"
        )
        assert approval.decided_at is not None
        assert (approval.executed_at is not None) is winning_decision
        assert (
            approval.execution_started_at is not None
        ) is winning_decision

    snapshot = await graph.aget_state({
        "configurable": {"thread_id": str(thread_id)}
    })

    assert snapshot.values["approval_decision"] is winning_decision

    gateway.chat.assert_awaited_once()
    executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_graph_factory_uses_current_permissions(
    setup_and_teardown_db,
    owned_thread,
):
    from unittest.mock import Mock

    user_id, thread_id = owned_thread

    async with setup_and_teardown_db() as session:
        thread = await session.get(Thread, thread_id)
        agent = await session.get(Agent, thread.agent_id)
        agent.allowed_tools = []
        await session.commit()

    graph = AsyncMock()
    graph.ainvoke.return_value = {}

    graph_factory = Mock(return_value=graph)

    async with setup_and_teardown_db() as session:
        result = await invoke_thread(
            session,
            thread_id=thread_id,
            user_id=user_id,
            message="Hello",
            graph_factory=graph_factory,
        )

        assert result["status"] == "idle"

    graph_factory.assert_called_once_with(frozenset())
    graph.ainvoke.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [True, False])
async def test_sensitive_handler_execution_count(
    setup_and_teardown_db,
    owned_thread,
    interrupted_thread,
    gateway,
    monkeypatch,
    decision,
):
    from dataclasses import replace
    from app.agents import execution

    user_id, thread_id = owned_thread
    graph, executor, identity = interrupted_thread

    original_get_tool = execution.get_tool
    original_tool = original_get_tool("send_email")
    handler = AsyncMock(wraps=original_tool.handler)

    def get_test_tool(name):
        tool = original_get_tool(name)
        if name == "send_email":
            return replace(tool, handler=handler)
        return tool

    monkeypatch.setattr(execution, "get_tool", get_test_tool)

    async with setup_and_teardown_db() as session:
        await execution.resume_thread(
            session,
            **identity,
            thread_id=thread_id,
            user_id=user_id,
            decision=decision,
            graph=graph,
        )

    async with setup_and_teardown_db() as session:
        with pytest.raises(HTTPException) as exc:
            await execution.resume_thread(
                session,
                **identity,
                thread_id=thread_id,
                user_id=user_id,
                decision=decision,
                graph=graph,
            )

        assert exc.value.status_code == 409

        approval = await session.get(
            Approval, identity["approval_ids"][0]
        )

        call = await session.get(
            ToolCall, approval.tool_call_id
        )

        if decision:
            handler.assert_awaited_once_with(**call.arguments)
            assert approval.executed_at is not None
            assert call.result is not None
        else:
            handler.assert_not_awaited()
            assert approval.execution_started_at is None
            assert approval.executed_at is None
            assert call.result is None

    gateway.chat.assert_awaited_once()
    executor.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_handler_is_not_reexecuted(
    setup_and_teardown_db,
    owned_thread,
    interrupted_thread,
    gateway,
    monkeypatch,
):
    from dataclasses import replace
    from app.agents import execution

    user_id, thread_id = owned_thread
    graph, executor, identity = interrupted_thread

    original_get_tool = execution.get_tool

    async def failing_handler(**arguments):
        async with setup_and_teardown_db() as session:
            approval = await session.get(
                Approval, identity["approval_ids"][0]
            )

            assert approval.status == "approved"
            assert approval.execution_started_at is not None
            assert approval.executed_at is None

        raise RuntimeError("Simulated uncertain execution")

    handler = AsyncMock(side_effect=failing_handler)

    def get_test_tool(name):
        tool = original_get_tool(name)
        if name == "send_email":
            return replace(tool, handler=handler)
        return tool

    monkeypatch.setattr(execution, "get_tool", get_test_tool)

    async with setup_and_teardown_db() as session:
        with pytest.raises(
            RuntimeError,
            match="Simulated uncertain execution",
        ):
            await execution.resume_thread(
                session,
                **identity,
                thread_id=thread_id,
                user_id=user_id,
                decision=True,
                graph=graph,
            )

    async with setup_and_teardown_db() as session:
        with pytest.raises(HTTPException) as exc:
            await execution.resume_thread(
                session,
                **identity,
                thread_id=thread_id,
                user_id=user_id,
                decision=True,
                graph=graph,
            )

        assert exc.value.status_code == 409

        approval = await session.get(
            Approval, identity["approval_ids"][0]
        )

        thread = await session.get(Thread, thread_id)

        call = await session.get(
            ToolCall, approval.tool_call_id
        )

        assert approval.status == "approved"
        assert approval.execution_started_at is not None
        assert approval.executed_at is None
        assert call.result is None
        assert thread.status == "blocked"
        assert thread.execution_outcome == "outcome_unknown"

    handler.assert_awaited_once()
    gateway.chat.assert_awaited_once()
    executor.execute.assert_not_awaited()

    snapshot = await graph.aget_state({
        "configurable": {"thread_id": str(thread_id)}
    })

    assert snapshot.next == ("approval",)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [True, False])
async def test_resume_http_success(
    client,
    owned_thread,
    interrupted_thread,
    gateway,
    monkeypatch,
    decision,
):
    from app.main import app
    from app.api.deps import get_current_user
    from app.core.config import settings
    from app.db.session import AsyncSessionLocal

    user_id, thread_id = owned_thread
    graph, executor, identity = interrupted_thread

    monkeypatch.setattr(settings, "anthropic_api_key", None)
    monkeypatch.setattr(settings, "llm_model", None)

    payload = {
        "run_id": str(identity["run_id"]),
        "approval_ids": [
            str(value) for value in identity["approval_ids"]
        ],
        "decision": decision,
    }

    app.dependency_overrides[get_current_user] = lambda: user_id

    try:
        response = await client.post(
            f"/threads/{thread_id}/resume",
            json=payload,
        )

        assert response.status_code == 200
        assert response.json() == {
            "thread_id": str(thread_id),
            "run_id": payload["run_id"],
            "status": "idle",
            "approval_decision": decision,
            "email_deliveries": [{
                "approval_id": str(identity["approval_ids"][0]),
                "delivery_mode": "simulated",
                "delivery_outcome": "simulated" if decision else "rejected",
            }],
        }

        duplicate = await client.post(
            f"/threads/{thread_id}/resume",
            json=payload,
        )

        assert duplicate.status_code == 409

        async with AsyncSessionLocal() as session:
            approval = await session.get(
                Approval, identity["approval_ids"][0]
            )

            assert approval.status == (
                "approved" if decision else "rejected"
            )

            assert (approval.executed_at is not None) is decision

            call = await session.get(
                ToolCall, approval.tool_call_id
            )

            assert (call.result is not None) is decision

            thread = await session.get(Thread, thread_id)
            assert thread.status == "idle"

        gateway.chat.assert_awaited_once()
        executor.execute.assert_not_awaited()

    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario, expected_status",
    [
        ("unauthenticated", 401),
        ("foreign_owner", 404),
        ("client_arguments", 422),
        ("client_user_id", 422),
        ("invalid_decision", 422),
        ("stale_run", 409),
        ("wrong_approval", 409),
    ],
)
async def test_resume_http_security(
    client,
    owned_thread,
    interrupted_thread,
    gateway,
    scenario,
    expected_status,
):
    from app.main import app
    from app.api.deps import get_current_user
    from app.db.session import AsyncSessionLocal

    user_id, thread_id = owned_thread
    graph, executor, identity = interrupted_thread

    payload = {
        "run_id": str(identity["run_id"]),
        "approval_ids": [
            str(value) for value in identity["approval_ids"]
        ],
        "decision": True,
    }

    if scenario != "unauthenticated":
        requesting_user = (
            uuid.uuid4()
            if scenario == "foreign_owner"
            else user_id
        )

        app.dependency_overrides[get_current_user] = (
            lambda: requesting_user
        )

    if scenario == "client_arguments":
        payload["arguments"] = {"to": "modified@example.test"}

    elif scenario == "client_user_id":
        payload["user_id"] = str(uuid.uuid4())

    elif scenario == "invalid_decision":
        payload["decision"] = "true"

    elif scenario == "stale_run":
        payload["run_id"] = str(uuid.uuid4())

    elif scenario == "wrong_approval":
        payload["approval_ids"] = [str(uuid.uuid4())]

    try:
        response = await client.post(
            f"/threads/{thread_id}/resume",
            json=payload,
        )

        assert response.status_code == expected_status

        async with AsyncSessionLocal() as session:
            approval = await session.get(
                Approval, identity["approval_ids"][0]
            )

            assert approval.status == "pending"
            assert approval.decided_at is None
            assert approval.execution_started_at is None
            assert approval.executed_at is None

            call = await session.get(
                ToolCall, approval.tool_call_id
            )

            assert call.result is None

            thread = await session.get(Thread, thread_id)
            assert thread.status == "waiting_approval"

        gateway.chat.assert_awaited_once()
        executor.execute.assert_not_awaited()

    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "modified_arguments",
        "duplicate_proposal",
        "different_interrupt",
        "run_mismatch",
        "incomplete_batch",
    ],
)
async def test_approval_rejects_invalid_replay(
    setup_and_teardown_db,
    owned_thread,
    proposal,
    scenario,
):
    from copy import deepcopy

    user_id, thread_id = owned_thread
    original = deepcopy(proposal)

    if scenario == "incomplete_batch":
        extra = deepcopy(original[0])
        extra["id"] = "second-proposal"
        original.append(extra)

    async with setup_and_teardown_db() as session:
        assert await thread_repo.acquire(
            session,
            id=thread_id,
            user_id=user_id,
        )
        await session.commit()

        approval_ids = await approval_repo.record_interruption(
            session,
            thread_id=thread_id,
            user_id=user_id,
            interrupt_id="replay-security",
            tool_calls=original,
        )
        await session.commit()

        replay = deepcopy(original)
        interrupt_id = "replay-security"

        if scenario == "modified_arguments":
            replay[0]["arguments"]["body"] = "Modified body"

        elif scenario == "duplicate_proposal":
            replay.append(deepcopy(replay[0]))

        elif scenario == "different_interrupt":
            interrupt_id = "different-interruption"

        elif scenario == "run_mismatch":
            thread = await session.get(Thread, thread_id)
            thread.run_id = uuid.uuid4()
            await session.commit()

        elif scenario == "incomplete_batch":
            replay.pop()

        with pytest.raises(ValueError):
            await approval_repo.record_interruption(
                session,
                thread_id=thread_id,
                user_id=user_id,
                interrupt_id=interrupt_id,
                tool_calls=replay,
            )

        await session.rollback()

        for model in (Approval, ToolCall):
            count = await session.scalar(
                select(func.count())
                .select_from(model)
                .where(model.thread_id == thread_id)
            )
            assert count == len(original)

        for approval_id, original_call in zip(
            approval_ids, original, strict=True
        ):
            approval = await session.get(Approval, approval_id)
            call = await session.get(
                ToolCall, approval.tool_call_id
            )

            assert approval.status == "pending"
            assert approval.decided_at is None
            assert approval.execution_started_at is None
            assert approval.executed_at is None
            assert call.arguments == original_call["arguments"]
            assert call.result is None


@pytest.mark.asyncio
async def test_expired_demo_cannot_approve_but_can_reject(
    client,
    owned_thread,
    interrupted_thread,
    gateway,
    monkeypatch,
):
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import select
    from app.main import app
    from app.api.deps import get_current_user
    from app.db.models import User, IdempotencyKey
    from app.db.session import AsyncSessionLocal
    from app.agents import execution

    user_id, thread_id = owned_thread
    graph, executor, identity = interrupted_thread

    async with AsyncSessionLocal() as session:
        user = await session.get(User, user_id)

        user.is_owner = False
        user.is_demo = True
        user.demo_expires_at = (
            datetime.now(timezone.utc)
            - timedelta(seconds=1)
        )

        await session.commit()

    payload = {
        "run_id": str(identity["run_id"]),
        "approval_ids": [
            str(value) for value in identity["approval_ids"]
        ],
        "decision": True,
    }

    headers = {"Idempotency-Key": str(uuid.uuid4())}

    from unittest.mock import Mock

    handler_lookup = Mock(wraps=execution.get_tool)
    monkeypatch.setattr(execution, "get_tool", handler_lookup)

    app.dependency_overrides[get_current_user] = lambda: user_id

    try:
        blocked = await client.post(
            f"/threads/{thread_id}/resume",
            json=payload,
            headers=headers,
        )

        assert blocked.status_code == 403
        assert blocked.json()["code"] == "demo_expired"
        handler_lookup.assert_not_called()

        async with AsyncSessionLocal() as session:
            approval = await session.get(
                Approval, identity["approval_ids"][0]
            )

            thread = await session.get(Thread, thread_id)

            assert approval.status == "pending"
            assert approval.execution_started_at is None
            assert approval.executed_at is None
            assert thread.status == "waiting_approval"

            reservation = await session.scalar(
                select(IdempotencyKey).where(
                    IdempotencyKey.thread_id == thread_id,
                    IdempotencyKey.operation == "resume",
                )
            )

            assert reservation is None

        rejected = await client.post(
            f"/threads/{thread_id}/resume",
            json={**payload, "decision": False},
            headers=headers,
        )

        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["approval_decision"] is False

        async with AsyncSessionLocal() as session:
            approval = await session.get(
                Approval, identity["approval_ids"][0]
            )

            thread = await session.get(Thread, thread_id)

            call = await session.get(
                ToolCall, approval.tool_call_id
            )

            assert approval.status == "rejected"
            assert approval.execution_started_at is None
            assert approval.executed_at is None
            assert call.result is None
            assert thread.status == "idle"

        gateway.chat.assert_awaited_once()
        executor.execute.assert_not_awaited()

    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_unsupported_history_does_not_reserve_execution(
    client,
    owned_thread,
    interrupted_thread,
    gateway,
    monkeypatch,
):
    from sqlalchemy import select
    from unittest.mock import Mock
    from app.main import app
    from app.api.deps import get_current_user
    from app.api.routes import threads
    from app.core.config import settings
    from app.db.models import User, IdempotencyKey
    from app.db.session import AsyncSessionLocal

    user_id, thread_id = owned_thread
    graph, executor, identity = interrupted_thread

    async with AsyncSessionLocal() as session:
        user = await session.get(User, user_id)
        user.is_owner = True
        await session.commit()

    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
    monkeypatch.setattr(settings, "llm_model", "mock-model")

    provider = Mock(return_value=gateway)
    monkeypatch.setattr(threads, "AnthropicAdapter", provider)

    app.dependency_overrides[get_current_user] = lambda: user_id

    try:
        rejected = await client.post(
            f"/threads/{thread_id}/resume",
            json={
                "run_id": str(identity["run_id"]),
                "approval_ids": [
                    str(value)
                    for value in identity["approval_ids"]
                ],
                "decision": False,
            },
        )

        assert rejected.status_code == 200, rejected.text

        # Corrupt approval back to pending so history is genuinely unresolved.
        async with AsyncSessionLocal() as session:
            approval = await session.get(Approval, identity["approval_ids"][0])
            approval.status = "pending"
            approval.decided_at = None
            await session.commit()

        headers = {"Idempotency-Key": str(uuid.uuid4())}

        for _ in range(2):
            response = await client.post(
                f"/threads/{thread_id}/invoke",
                headers=headers,
                json={"message": "Continue conversation"},
            )

            assert response.status_code == 409
            assert response.json()["code"] == "unsupported_history"

        async with AsyncSessionLocal() as session:
            thread = await session.get(Thread, thread_id)

            assert thread.status == "idle"
            assert thread.run_id == identity["run_id"]

            reservation = await session.scalar(
                select(IdempotencyKey).where(
                    IdempotencyKey.thread_id == thread_id,
                    IdempotencyKey.operation == "invoke",
                )
            )

            assert reservation is None

        provider.assert_not_called()
        gateway.chat.assert_awaited_once()
        executor.execute.assert_not_awaited()

    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_concurrent_unsupported_history(
    client,
    owned_thread,
    interrupted_thread,
    gateway,
    monkeypatch,
):
    import asyncio
    from sqlalchemy import select
    from unittest.mock import Mock
    from app.auth.tokens import create_access_token
    from app.api.routes import threads
    from app.core.config import settings
    from app.db.models import User, IdempotencyKey
    from app.db.session import AsyncSessionLocal

    user_id, thread_id = owned_thread
    graph, executor, identity = interrupted_thread

    async with AsyncSessionLocal() as session:
        user = await session.get(User, user_id)
        user.is_owner = True
        await session.commit()

    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
    monkeypatch.setattr(settings, "llm_model", "mock-model")

    provider = Mock(return_value=gateway)
    monkeypatch.setattr(threads, "AnthropicAdapter", provider)

    headers = {
        "Authorization": f"Bearer {create_access_token(user_id)}",
        "Idempotency-Key": str(uuid.uuid4()),
    }

    rejected = await client.post(
        f"/threads/{thread_id}/resume",
        headers=headers,
        json={
            "run_id": str(identity["run_id"]),
            "approval_ids": [
                str(value)
                for value in identity["approval_ids"]
            ],
            "decision": False,
        },
    )

    assert rejected.status_code == 200, rejected.text

    # Corrupt approval back to pending so history is genuinely unresolved.
    async with AsyncSessionLocal() as session:
        approval = await session.get(Approval, identity["approval_ids"][0])
        approval.status = "pending"
        approval.decided_at = None
        await session.commit()

    responses = await asyncio.wait_for(
        asyncio.gather(*[
            client.post(
                f"/threads/{thread_id}/invoke",
                headers=headers,
                json={"message": "Continue conversation"},
            )
            for _ in range(2)
        ]),
        timeout=15,
    )

    for response in responses:
        assert response.status_code == 409, response.text
        assert response.json()["code"] == "unsupported_history"

    async with AsyncSessionLocal() as session:
        thread = await session.get(Thread, thread_id)

        assert thread.status == "idle"
        assert thread.run_id == identity["run_id"]

        reservation = await session.scalar(
            select(IdempotencyKey).where(
                IdempotencyKey.thread_id == thread_id,
                IdempotencyKey.operation == "invoke",
            )
        )

        assert reservation is None

    provider.assert_not_called()
    gateway.chat.assert_awaited_once()
    executor.execute.assert_not_awaited()

@pytest.mark.asyncio
async def test_history_rechecks_running_state(
    client, owned_thread, interrupted_thread, monkeypatch
):
    from unittest.mock import Mock, AsyncMock
    from app.api.routes import threads
    from app.auth.tokens import create_access_token
    from app.db.session import AsyncSessionLocal

    user_id, thread_id = owned_thread
    graph, _, identity = interrupted_thread

    original_snapshot = graph.aget_state

    async def read_during_execution(config):
        snapshot = await original_snapshot(config)

        async with AsyncSessionLocal() as session:
            thread = await session.get(Thread, thread_id)
            thread.status = "running"
            await session.commit()

        return snapshot

    checkpointer = Mock()
    checkpointer.setup = AsyncMock()
    checkpointer.close = AsyncMock()

    history_graph = Mock()
    history_graph.aget_state = AsyncMock(
        side_effect=read_during_execution
    )

    monkeypatch.setattr(
        threads, "get_checkpointer",
        Mock(return_value=checkpointer),
    )
    monkeypatch.setattr(
        threads, "compile_agent_graph",
        Mock(return_value=history_graph),
    )

    response = await client.get(
        f"/threads/{thread_id}/messages",
        headers={
            "Authorization": f"Bearer {create_access_token(user_id)}"
        },
    )

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "thread_busy"

    history_graph.aget_state.assert_awaited_once()
    checkpointer.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_invoke_rechecks_history_after_initial_admission(
    client, owned_thread, gateway, monkeypatch
):
    import asyncio
    from unittest.mock import Mock
    from app.api.routes import threads
    from app.auth.tokens import create_access_token
    from app.core.config import settings
    from app.db.models import User, IdempotencyKey
    from app.db.session import AsyncSessionLocal
    from app.agents.execution import resume_thread

    user_id, thread_id = owned_thread

    async with AsyncSessionLocal() as session:
        user = await session.get(User, user_id)
        user.is_owner = True
        await session.commit()

    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
    monkeypatch.setattr(settings, "llm_model", "mock-model")

    provider = Mock(return_value=gateway)
    monkeypatch.setattr(threads, "AnthropicAdapter", provider)

    executor = AsyncMock()
    checkpointer = await setup_checkpointer()

    original_lock = threads.thread_repo.lock_owned_thread
    reached_lock = asyncio.Event()
    continue_request = asyncio.Event()

    async def delayed_lock(*args, **kwargs):
        reached_lock.set()
        await continue_request.wait()
        return await original_lock(*args, **kwargs)

    monkeypatch.setattr(
        threads.thread_repo,
        "lock_owned_thread",
        delayed_lock,
    )

    request_task = None

    try:
        graph = compile_agent_graph(
            checkpointer.saver,
            gateway=gateway,
            model="mock-model",
            executor=executor,
        )

        request_task = asyncio.create_task(
            client.post(
                f"/threads/{thread_id}/invoke",
                headers={
                    "Authorization": (
                        f"Bearer {create_access_token(user_id)}"
                    ),
                    "Idempotency-Key": str(uuid.uuid4()),
                },
                json={"message": "Continue conversation"},
            )
        )

        await asyncio.wait_for(reached_lock.wait(), timeout=15)

        async with AsyncSessionLocal() as session:
            first = await invoke_thread(
                session,
                thread_id=thread_id,
                user_id=user_id,
                message="Send an email",
                graph=graph,
            )

            assert first["status"] == "waiting_approval"

            await resume_thread(
                session,
                thread_id=thread_id,
                user_id=user_id,
                run_id=uuid.UUID(first["run_id"]),
                approval_ids=[
                    uuid.UUID(value)
                    for value in first["approval_ids"]
                ],
                decision=False,
                graph=graph,
            )

            # Corrupt approval back to pending so history is genuinely unresolved.
            approval = await session.get(Approval, uuid.UUID(first["approval_ids"][0]))
            approval.status = "pending"
            approval.decided_at = None
            await session.commit()

        continue_request.set()

        response = await asyncio.wait_for(
            request_task, timeout=15
        )

        assert response.status_code == 409, response.text
        assert response.json()["code"] == "unsupported_history"

        async with AsyncSessionLocal() as session:
            thread = await session.get(Thread, thread_id)

            assert thread.status == "idle"
            assert str(thread.run_id) == first["run_id"]

            reservation = await session.scalar(
                select(IdempotencyKey).where(
                    IdempotencyKey.thread_id == thread_id,
                    IdempotencyKey.operation == "invoke",
                )
            )

            assert reservation is None

        provider.assert_not_called()
        gateway.chat.assert_awaited_once()
        executor.execute.assert_not_awaited()

    finally:
        continue_request.set()

        if request_task is not None and not request_task.done():
            request_task.cancel()
            await asyncio.gather(
                request_task, return_exceptions=True
            )

        await checkpointer.close()


def _staged_execution_timeout(monkeypatch):
    from types import SimpleNamespace
    from app.agents import execution

    timer = asyncio.timeout(None)

    def timeout(seconds):
        return timer if seconds == 0.1 else asyncio.timeout(seconds)

    # Patch only this module's reference; other asyncio users retain their timers.
    monkeypatch.setattr(execution, "asyncio", SimpleNamespace(
        timeout=timeout, CancelledError=asyncio.CancelledError,
    ))
    monkeypatch.setattr(execution, "EXECUTION_TIMEOUT_SECONDS", 0.1)
    return timer


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["timeout", "cancel"])
@pytest.mark.parametrize("decision", [True, False])
async def test_resume_termination_preserves_claims(
    setup_and_teardown_db, owned_thread, interrupted_thread, monkeypatch, mode, decision,
):
    from app.agents import execution
    owner, tid = owned_thread
    graph, _, identity = interrupted_thread
    entered = asyncio.Event()
    timer = _staged_execution_timeout(monkeypatch) if mode == "timeout" else None

    async def blocked_resume(**kwargs):
        if timer is not None:
            timer.reschedule(asyncio.get_running_loop().time() + 0.1)
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(execution, "resume_interrupted_graph", blocked_resume)
    if mode == "cancel":
        monkeypatch.setattr(execution, "EXECUTION_TIMEOUT_SECONDS", 10)
    async with setup_and_teardown_db() as session:
        task = asyncio.create_task(execution.resume_thread(
            session, thread_id=tid, user_id=owner, decision=decision, graph=graph, **identity,
        ))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            if mode == "cancel":
                task.cancel()
            with pytest.raises(TimeoutError if mode == "timeout" else asyncio.CancelledError):
                await task
            if timer is not None:
                assert timer.expired()
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    async with setup_and_teardown_db() as session:
        thread = await session.get(Thread, tid)
        assert thread.status == "blocked"
        assert thread.run_id == identity["run_id"]
        assert thread.execution_outcome == ("outcome_unknown" if decision else "failed")
        approval = await session.get(Approval, identity["approval_ids"][0])
        assert (approval.execution_started_at is not None) is decision
        assert (approval.executed_at is not None) is decision
        with pytest.raises(HTTPException):
            await execution.resume_thread(
                session, thread_id=tid, user_id=owner, decision=decision, graph=graph, **identity,
            )


@pytest.mark.asyncio
async def test_timeout_before_graph_resume_preserves_completed_claim(
    setup_and_teardown_db, owned_thread, interrupted_thread, monkeypatch,
):
    from app.agents import execution

    owner, tid = owned_thread
    graph, _, identity = interrupted_thread
    timer = _staged_execution_timeout(monkeypatch)
    committed = asyncio.Event()
    resume = AsyncMock(side_effect=AssertionError("graph resume must not execute"))
    audited = AsyncMock(wraps=execution.execute_audited)
    monkeypatch.setattr(execution, "resume_interrupted_graph", resume)
    monkeypatch.setattr(execution, "execute_audited", audited)

    async with setup_and_teardown_db() as session:
        commit = session.commit
        commits = 0

        async def commit_then_stall():
            nonlocal commits
            await commit()
            commits += 1
            if commits == 2:
                # The claim and simulated result are durable, but graph resume has not begun.
                timer.reschedule(asyncio.get_running_loop().time() + 0.1)
                committed.set()
                await asyncio.Event().wait()

        monkeypatch.setattr(session, "commit", commit_then_stall)
        task = asyncio.create_task(execution.resume_thread(
            session, thread_id=tid, user_id=owner, decision=True, graph=graph, **identity,
        ))
        try:
            await asyncio.wait_for(committed.wait(), 3)
            with pytest.raises(TimeoutError):
                await task
            assert timer.expired()
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    resume.assert_not_awaited()
    audited.assert_awaited_once()
    async with setup_and_teardown_db() as session:
        thread = await session.get(Thread, tid)
        assert thread.user_id == owner
        assert thread.run_id == identity["run_id"]
        assert thread.status == "blocked"
        assert thread.execution_outcome == "outcome_unknown"
        assert thread.execution_error_code == "execution_timeout"
        approval = await session.get(Approval, identity["approval_ids"][0])
        assert approval.run_id == identity["run_id"]
        assert approval.status == "approved"
        assert approval.execution_started_at is not None
        assert approval.executed_at is not None
        claim, completed = approval.execution_started_at, approval.executed_at
        call = await session.get(ToolCall, approval.tool_call_id)
        assert call.result["status"] == "mocked"
        with pytest.raises(HTTPException) as captured:
            await execution.resume_thread(
                session, thread_id=tid, user_id=owner, decision=True, graph=graph, **identity,
            )
        assert captured.value.status_code == 409
        await session.refresh(approval)
        assert (approval.execution_started_at, approval.executed_at) == (claim, completed)
    audited.assert_awaited_once()
    resume.assert_not_awaited()
