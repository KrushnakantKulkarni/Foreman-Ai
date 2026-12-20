import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.messages import ToolMessage
from sqlalchemy import func, select

from app.agents.graph import compile_agent_graph
from app.api.deps import get_current_user
from app.api.routes import threads
from app.checkpointer.postgres_saver import setup_checkpointer
from app.core.config import settings
from app.db.models import Agent, Approval, Document, Thread, User
from app.llm.gateway import LLMGateway
from app.llm.models import LLMResponse, ToolCall, Usage
from app.main import app
from app.tools.rag_tool import RAGTool


@pytest.mark.asyncio
async def test_automatic_rag_execution(
    client,
    setup_and_teardown_db,
    monkeypatch,
):
    # FR-096, FR-097, FR-098, FR-102

    vector = [1.0] + [0.0] * 1535

    async with setup_and_teardown_db() as session:
        owner = User(
            email=f"{uuid4()}@example.test",
            password_hash="test-only",
        )
        foreign_user = User(
            email=f"{uuid4()}@example.test",
            password_hash="test-only",
        )
        session.add_all([owner, foreign_user])
        await session.flush()

        agent = Agent(
            user_id=owner.id,
            name="Knowledge agent",
            instructions="Search owned documents",
            allowed_tools=["search_knowledge_base"],
        )
        session.add(agent)
        await session.flush()

        thread = Thread(
            user_id=owner.id,
            agent_id=agent.id,
            status="idle",
        )

        session.add_all([
            thread,
            Document(
                user_id=owner.id,
                filename="owned.txt",
                content="Owned knowledge",
                embedding=vector,
            ),
            Document(
                user_id=foreign_user.id,
                filename="foreign.txt",
                content="Foreign confidential knowledge",
                embedding=vector,
            ),
        ])

        await session.flush()
        user_id = owner.id
        thread_id = thread.id
        await session.commit()

    gateway = AsyncMock(spec=LLMGateway)
    gateway.chat.return_value = LLMResponse(
        content="",
        model="mock-model",
        usage=Usage(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
        ),
        tool_calls=[
            ToolCall(
                id="rag-call-1",
                name="search_knowledge_base",
                arguments={"query": "knowledge"},
            )
        ],
    )

    embedder = AsyncMock(return_value=vector)

    def make_rag_tool(api_key):
        return RAGTool(
            api_key=api_key,
            embedder=embedder,
        )

    monkeypatch.setattr(settings, "openai_api_key", "test-key")
    monkeypatch.setattr(settings, "llm_model", "mock-model")
    monkeypatch.setattr(
        threads, "OpenAIAdapter", lambda **kwargs: gateway
    )
    monkeypatch.setattr(
        threads, "RAGTool", make_rag_tool, raising=False
    )

    app.dependency_overrides[get_current_user] = lambda: user_id

    try:
        response = await client.post(
            f"/threads/{thread_id}/invoke",
            json={"message": "Search knowledge"},
        )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 200
    assert response.json()["status"] == "idle"

    async with setup_and_teardown_db() as session:
        thread = await session.get(Thread, thread_id)

        assert thread.status == "idle"
        assert thread.run_id is not None
        run_id = thread.run_id

        approval_count = await session.scalar(
            select(func.count())
            .select_from(Approval)
            .where(Approval.thread_id == thread_id)
        )

        assert approval_count == 0

    cp = await setup_checkpointer()

    try:
        graph = compile_agent_graph(cp.saver)

        snapshot = await graph.aget_state({
            "configurable": {
                "thread_id": str(thread_id),
            }
        })

        assert snapshot.next == ()
        assert snapshot.values["run_id"] == str(run_id)
        assert snapshot.values["iteration_count"] == 1

        message = snapshot.values["messages"][-1]

        assert isinstance(message, ToolMessage)
        assert message.tool_call_id == "rag-call-1"
        assert message.name == "search_knowledge_base"

        result = json.loads(message.content)

        assert result["status"] == "success"
        assert message.status == "success"
        assert len(result["result"]) == 1

        chunk = result["result"][0]

        assert chunk["filename"] == "owned.txt"
        assert chunk["content"] == "Owned knowledge"
        assert chunk["similarity_score"] > 0.99

        assert "foreign.txt" not in message.content
        assert "Foreign confidential knowledge" not in message.content

    finally:
        await cp.close()

    gateway.chat.assert_awaited_once()
    embedder.assert_awaited_once_with("knowledge")


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [True, False])
async def test_sensitive_http_execution_loop(
    client,
    setup_and_teardown_db,
    monkeypatch,
    decision,
):
    # FR-099, FR-100, FR-101, FR-102

    from dataclasses import replace
    from uuid import UUID

    from app.agents import execution
    from app.db.models import ToolCall as StoredToolCall

    async with setup_and_teardown_db() as session:
        owner = User(
            email=f"{uuid4()}@example.test",
            password_hash="test-only",
        )
        session.add(owner)
        await session.flush()

        agent = Agent(
            user_id=owner.id,
            name="Email agent",
            instructions="Request approval before sending email",
            allowed_tools=["send_email"],
        )
        session.add(agent)
        await session.flush()

        thread = Thread(
            user_id=owner.id,
            agent_id=agent.id,
            status="idle",
        )
        session.add(thread)
        await session.flush()

        user_id = owner.id
        thread_id = thread.id
        await session.commit()

    arguments = {
        "to": "recipient@example.test",
        "subject": "Integration test",
        "body": "Mock email body",
    }

    gateway = AsyncMock(spec=LLMGateway)
    gateway.chat.return_value = LLMResponse(
        content="",
        model="mock-model",
        usage=Usage(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
        ),
        tool_calls=[
            ToolCall(
                id="email-call-1",
                name="send_email",
                arguments=arguments,
            )
        ],
    )

    original_get_tool = execution.get_tool
    original_tool = original_get_tool("send_email")
    handler = AsyncMock(wraps=original_tool.handler)

    def get_test_tool(name):
        tool = original_get_tool(name)

        if name == "send_email":
            return replace(tool, handler=handler)

        return tool

    monkeypatch.setattr(
        execution, "get_tool", get_test_tool
    )
    monkeypatch.setattr(
        settings, "openai_api_key", "test-key"
    )
    monkeypatch.setattr(
        settings, "llm_model", "mock-model"
    )
    monkeypatch.setattr(
        threads, "OpenAIAdapter", lambda **kwargs: gateway
    )

    app.dependency_overrides[get_current_user] = lambda: user_id

    try:
        invoked = await client.post(
            f"/threads/{thread_id}/invoke",
            json={"message": "Send a test email"},
        )

        assert invoked.status_code == 200

        pending = invoked.json()

        assert pending["status"] == "waiting_approval"
        assert len(pending["approval_ids"]) == 1

        run_id = UUID(pending["run_id"])
        approval_id = UUID(pending["approval_ids"][0])

        handler.assert_not_awaited()

        async with setup_and_teardown_db() as session:
            thread = await session.get(Thread, thread_id)
            approval = await session.get(Approval, approval_id)
            call = await session.get(
                StoredToolCall, approval.tool_call_id
            )

            assert thread.status == "waiting_approval"
            assert thread.run_id == run_id
            assert approval.run_id == run_id
            assert approval.user_id == user_id
            assert approval.thread_id == thread_id
            assert approval.status == "pending"
            assert approval.decided_at is None
            assert approval.execution_started_at is None
            assert approval.executed_at is None
            assert call.arguments == arguments
            assert call.result is None

        config = {
            "configurable": {"thread_id": str(thread_id)}
        }

        cp = await setup_checkpointer()

        try:
            graph = compile_agent_graph(cp.saver)
            snapshot = await graph.aget_state(config)

            assert snapshot.next == ("approval",)
            assert snapshot.values["run_id"] == str(run_id)
            assert len(snapshot.interrupts) == 1

            proposal = snapshot.interrupts[0].value

            assert proposal["type"] == "human_approval_required"
            assert proposal["tool_calls"] == [
                {
                    "id": "email-call-1",
                    "name": "send_email",
                    "arguments": arguments,
                }
            ]

        finally:
            await cp.close()

        # Resume must not require another provider call.
        monkeypatch.setattr(settings, "openai_api_key", None)
        monkeypatch.setattr(settings, "llm_model", None)

        payload = {
            "run_id": str(run_id),
            "approval_ids": [str(approval_id)],
            "decision": decision,
        }

        resumed = await client.post(
            f"/threads/{thread_id}/resume",
            json=payload,
        )

        assert resumed.status_code == 200
        assert resumed.json() == {
            "thread_id": str(thread_id),
            "status": "idle",
            "approval_decision": decision,
        }

        duplicate = await client.post(
            f"/threads/{thread_id}/resume",
            json=payload,
        )

        assert duplicate.status_code == 409

        async with setup_and_teardown_db() as session:
            thread = await session.get(Thread, thread_id)
            approval = await session.get(Approval, approval_id)
            call = await session.get(
                StoredToolCall, approval.tool_call_id
            )

            assert thread.status == "idle"
            assert thread.run_id == run_id

            assert approval.status == (
                "approved" if decision else "rejected"
            )

            assert approval.decided_at is not None
            assert (approval.execution_started_at is not None) is decision
            assert (approval.executed_at is not None) is decision
            assert call.arguments == arguments

            if decision:
                assert call.result == {
                    "status": "mocked",
                    "to": arguments["to"],
                    "subject": arguments["subject"],
                }
            else:
                assert call.result is None

            for model in (Approval, StoredToolCall):
                count = await session.scalar(
                    select(func.count())
                    .select_from(model)
                    .where(model.thread_id == thread_id)
                )
                assert count == 1

        cp = await setup_checkpointer()

        try:
            graph = compile_agent_graph(cp.saver)
            snapshot = await graph.aget_state(config)

            assert snapshot.next == ()
            assert not snapshot.interrupts
            assert snapshot.values["run_id"] == str(run_id)
            assert snapshot.values["approval_decision"] is decision
            assert snapshot.values["iteration_count"] == 1

        finally:
            await cp.close()

        if decision:
            handler.assert_awaited_once_with(**arguments)
        else:
            handler.assert_not_awaited()

        gateway.chat.assert_awaited_once()

    finally:
        app.dependency_overrides.pop(get_current_user, None)
