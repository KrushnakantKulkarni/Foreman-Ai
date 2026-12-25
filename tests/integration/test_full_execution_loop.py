import datetime as demo_datetime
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


@pytest.fixture
def trace_exporter(monkeypatch):
    from langfuse import Langfuse
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    from app.core import observability

    from langfuse._client import span_processor

    monkeypatch.setattr(
        span_processor,
        "OTLPSpanExporter",
        lambda **kwargs: InMemorySpanExporter(),
    )

    exporter = InMemorySpanExporter()
    provider = TracerProvider()

    provider.add_span_processor(
        SimpleSpanProcessor(exporter)
    )

    sdk = Langfuse(
        public_key=f"pk-lf-foreman-test-{uuid4()}",
        secret_key="sk-lf-foreman-test",
        base_url="http://127.0.0.1:1",
        tracer_provider=provider,
        timeout=1,
    )

    monkeypatch.setattr(settings, "langfuse_enabled", True)
    monkeypatch.setattr(observability, "_client", sdk)

    try:
        yield exporter
    finally:
        sdk.shutdown()
        provider.shutdown()


@pytest.fixture(scope="module")
def audit_directory(tmp_path_factory):
    return tmp_path_factory.mktemp("rootsign-audit")


@pytest.fixture(params=[False, True], ids=["audit-off", "audit-on"])
def audit_mode(request, monkeypatch, audit_directory):
    from app.tools.audit import initialize_audit

    enabled = request.param

    monkeypatch.setattr(settings, "audit_enabled", enabled)
    monkeypatch.setattr(
        settings, "audit_data_dir", str(audit_directory)
    )

    if enabled:
        for key in (
            "ROOTSIGN_BACKEND",
            "ROOTSIGN_DATA_DIR",
            "ROOTSIGN_ON_RECORD_LOSS",
        ):
            monkeypatch.setenv(key, "")

        initialize_audit()

    directory = audit_directory / "sessions"
    before = set(directory.glob("*.jsonl"))

    yield enabled, directory, before


def assert_audit(
    audit_mode,
    *,
    user_id,
    thread_id,
    run_id,
    tool_name,
    forbidden,
    approval_id=None,
    executed=True,
):
    enabled, directory, before = audit_mode
    files = set(directory.glob("*.jsonl")) - before

    if not enabled or not executed:
        assert not files
        return

    assert len(files) == 1

    path = files.pop()
    evidence = path.read_text(encoding="utf-8")

    for value in (user_id, thread_id, run_id, tool_name):
        assert str(value) in evidence

    if approval_id is not None:
        assert str(approval_id) in evidence

    for value in forbidden:
        assert value not in evidence

    import os
    import subprocess
    import sys
    from pathlib import Path

    cli = Path(sys.executable).with_name(
        "rootsign.exe" if sys.platform == "win32" else "rootsign"
    )

    verification = subprocess.run(
        [str(cli), "verify", "--local", str(path)],
        capture_output=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        text=True,
    )

    assert verification.returncode == 0, verification.stdout + verification.stderr
    assert "VALID" in verification.stdout


@pytest.mark.asyncio
async def test_automatic_rag_execution(
    client,
    setup_and_teardown_db,
    monkeypatch,
    audit_mode,
    trace_exporter,
):
    # FR-096, FR-097, FR-098, FR-102

    # This injected gateway proposes RAG. Production adapters cannot.
    from dataclasses import replace
    from app.tools import registry

    rag_tool = replace(registry.TOOL_REGISTRY["search_knowledge_base"],
                       proposal_provider="openai", handler=RAGTool.search_documents)
    monkeypatch.setattr(registry, "TOOL_REGISTRY",
                        {**registry.TOOL_REGISTRY, rag_tool.name: rag_tool})

    vector = [1.0] + [0.0] * 1535

    async with setup_and_teardown_db() as session:
        owner = User(
            is_demo=True,
            demo_expires_at=(demo_datetime.datetime.now(demo_datetime.timezone.utc) + demo_datetime.timedelta(hours=24)),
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

    import asyncio

    async def delayed_chat(*args, **kwargs):
        await asyncio.sleep(0.02)
        return gateway.chat.return_value

    gateway.chat.side_effect = delayed_chat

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

    spans = trace_exporter.get_finished_spans()
    observations = {span.name: span for span in spans}

    expected = {
        "foreman.invoke",
        "llm.chat",
        "search_knowledge_base",
    }

    assert expected.issubset(observations)

    root = observations["foreman.invoke"]
    generation = observations["llm.chat"]
    tool = observations["search_knowledge_base"]

    assert root.parent is None

    for child in (generation, tool):
        assert child.context.trace_id == root.context.trace_id
        assert child.parent.span_id == root.context.span_id

    root_attributes = str(dict(root.attributes))

    for identifier in (
        response.headers["X-Request-ID"],
        user_id,
        thread_id,
        run_id,
    ):
        assert str(identifier) in root_attributes

    exported = " ".join(
        span.to_json() for span in spans
    )

    for private_value in (
        "Search knowledge",
        "Owned knowledge",
        "Foreign confidential knowledge",
        "owned.txt",
        "foreign.txt",
        "test-key",
    ):
        assert private_value not in exported

    assert "mock-model" in str(dict(generation.attributes))

    usage = json.loads(
        generation.attributes["langfuse.observation.usage_details"]
    )

    assert usage == {
        "input": 10,
        "output": 5,
        "total": 15,
    }

    assert generation.end_time > generation.start_time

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

    assert_audit(
        audit_mode,
        user_id=user_id,
        thread_id=thread_id,
        run_id=run_id,
        tool_name="search_knowledge_base",
        forbidden=[
            '"knowledge"',
            "owned.txt",
            "Owned knowledge",
            "foreign.txt",
            "Foreign confidential knowledge",
        ],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "audit_mode,decision,failed_event",
    [
        (False, True, None),
        (False, False, None),
        (True, True, None),
        (True, False, None),
        (True, True, "SESSION_OPEN"),
        (True, True, "ACTION_RECORD"),
        (True, True, "SESSION_CLOSE"),
    ],
    indirect=["audit_mode"],
)
async def test_sensitive_http_execution_loop(
    client,
    setup_and_teardown_db,
    monkeypatch,
    audit_mode,
    decision,
    failed_event,
    trace_exporter,
):
    # FR-099, FR-100, FR-101, FR-102

    from dataclasses import replace
    from uuid import UUID

    from app.agents import execution
    from app.db.models import ToolCall as StoredToolCall

    async with setup_and_teardown_db() as session:
        owner = User(
            is_demo=True,
            demo_expires_at=(demo_datetime.datetime.now(demo_datetime.timezone.utc) + demo_datetime.timedelta(hours=24)),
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
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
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
        settings, "anthropic_api_key", "test-key"
    )
    monkeypatch.setattr(
        settings, "llm_model", "mock-model"
    )
    monkeypatch.setattr(
        threads, "AnthropicAdapter", lambda **kwargs: gateway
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

        invoke_spans = trace_exporter.get_finished_spans()
        observations = {span.name: span for span in invoke_spans}

        assert "foreman.invoke" in observations
        assert "llm.chat" in observations
        assert "send_email" not in observations

        invoke_root = observations["foreman.invoke"]
        generation = observations["llm.chat"]

        assert generation.context.trace_id == invoke_root.context.trace_id
        assert generation.parent.span_id == invoke_root.context.span_id

        attributes = str(dict(invoke_root.attributes))

        for identifier in (
            invoked.headers["X-Request-ID"],
            user_id,
            thread_id,
            run_id,
        ):
            assert str(identifier) in attributes

        trace_exporter.clear()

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
        monkeypatch.setattr(settings, "anthropic_api_key", None)
        monkeypatch.setattr(settings, "llm_model", None)

        payload = {
            "run_id": str(run_id),
            "approval_ids": [str(approval_id)],
            "decision": decision,
        }

        if failed_event is not None:
            from rootsign import JsonlIngestClient
            from rootsign.errors import RecordPersistenceError

            original_append = JsonlIngestClient._append_line

            def failing_append(self, session_id, record, *, do_fsync):
                if record["event_type"] == failed_event:
                    raise OSError("Synthetic audit storage failure")

                return original_append(
                    self, session_id, record, do_fsync=do_fsync
                )

            monkeypatch.setattr(
                JsonlIngestClient, "_append_line", failing_append
            )

            with pytest.raises(RecordPersistenceError):
                await client.post(
                    f"/threads/{thread_id}/resume",
                    json=payload,
                )

            monkeypatch.setattr(
                JsonlIngestClient, "_append_line", original_append
            )

            duplicate = await client.post(
                f"/threads/{thread_id}/resume",
                json=payload,
            )

            assert duplicate.status_code == 409

            async with setup_and_teardown_db() as session:
                approval = await session.get(Approval, approval_id)
                thread = await session.get(Thread, thread_id)
                call = await session.get(
                    StoredToolCall, approval.tool_call_id
                )

                assert approval.status == "approved"
                assert approval.execution_started_at is not None
                assert approval.executed_at is None
                assert call.result is None
                assert thread.status == "blocked"
                assert thread.execution_outcome == "outcome_unknown"
                assert thread.run_id == run_id

            if failed_event == "SESSION_OPEN":
                handler.assert_not_awaited()
            else:
                handler.assert_awaited_once_with(**arguments)

            gateway.chat.assert_awaited_once()

            spans = trace_exporter.get_finished_spans()

            tool_spans = [
                span for span in spans
                if span.name == "send_email"
            ]

            assert len(tool_spans) == (
                0 if failed_event == "SESSION_OPEN" else 1
            )

            assert not any(
                span.name == "llm.chat" for span in spans
            )

            exported = " ".join(span.to_json() for span in spans)

            for private_value in arguments.values():
                assert private_value not in exported

            return

        replay_headers = {
            "Idempotency-Key": str(uuid4())
        }

        resumed = await client.post(
            f"/threads/{thread_id}/resume",
            json=payload,
            headers=replay_headers,
        )

        assert resumed.status_code == 200

        replayed = await client.post(
            f"/threads/{thread_id}/resume",
            json=payload,
            headers=replay_headers,
        )

        assert replayed.status_code == 200
        assert replayed.json() == resumed.json()

        if decision:
            handler.assert_awaited_once_with(**arguments)
        else:
            handler.assert_not_awaited()

        gateway.chat.assert_awaited_once()

        conflict = await client.post(
            f"/threads/{thread_id}/resume",
            json={**payload, "decision": not decision},
            headers=replay_headers,
        )

        assert conflict.status_code == 409
        assert conflict.json()["code"] == "idempotency_conflict"

        spans = trace_exporter.get_finished_spans()
        observations = {span.name: span for span in spans}

        assert "foreman.resume" in observations
        assert "llm.chat" not in observations

        resume_root = observations["foreman.resume"]

        assert resume_root.parent is None
        assert resume_root.context.trace_id != invoke_root.context.trace_id

        assert (
            resumed.headers["X-Request-ID"]
            != invoked.headers["X-Request-ID"]
        )

        attributes = str(dict(resume_root.attributes))

        for identifier in (
            resumed.headers["X-Request-ID"],
            user_id,
            thread_id,
            run_id,
        ):
            assert str(identifier) in attributes

        tool_spans = [
            span for span in spans
            if span.name == "send_email"
        ]

        assert len(tool_spans) == int(decision)

        if decision:
            tool = tool_spans[0]

            assert tool.context.trace_id == resume_root.context.trace_id
            assert tool.parent.span_id == resume_root.context.span_id

        exported = " ".join(
            span.to_json() for span in (*invoke_spans, *spans)
        )

        for private_value in (
            *arguments.values(),
            "Send a test email",
            "test-key",
        ):
            assert private_value not in exported

        assert resumed.json() == {
            "thread_id": str(thread_id),
            "run_id": str(run_id),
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

        assert_audit(
            audit_mode,
            user_id=user_id,
            thread_id=thread_id,
            run_id=run_id,
            approval_id=approval_id,
            tool_name="send_email",
            forbidden=list(arguments.values()),
            executed=decision,
        )

    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("audit_mode", [True], indirect=True)
async def test_audit_handler_failure(audit_mode, caplog):
    from app.tools.audit import execute_audited

    handler = AsyncMock(
        side_effect=RuntimeError("PRIVATE_FAILURE_MARKER")
    )

    with pytest.raises(RuntimeError, match="PRIVATE_FAILURE_MARKER"):
        await execute_audited(
            tool_name="send_email",
            handler=handler,
            arguments={"body": "PRIVATE_EMAIL_BODY"},
            user_id=uuid4(),
            thread_id=uuid4(),
            run_id=uuid4(),
            approval_id=uuid4(),
        )

    handler.assert_awaited_once()

    _, directory, before = audit_mode
    files = set(directory.glob("*.jsonl")) - before

    assert len(files) == 1

    evidence = files.pop().read_text(encoding="utf-8")
    records = [json.loads(line) for line in evidence.splitlines()]

    actions = [
        record for record in records
        if record["event_type"] == "ACTION_RECORD"
    ]

    assert len(actions) == 1
    assert actions[0]["output_hash"] is None
    assert actions[0]["output_redacted"] is None

    for marker in ("PRIVATE_FAILURE_MARKER", "PRIVATE_EMAIL_BODY"):
        assert marker not in evidence
        assert marker not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("audit_mode", [True], indirect=True)
@pytest.mark.parametrize(
    "failed_event, expected_calls",
    [
        ("SESSION_OPEN", 0),
        ("ACTION_RECORD", 1),
    ],
)
async def test_audit_storage_failure(
    audit_mode, monkeypatch, failed_event, expected_calls
):
    from rootsign import JsonlIngestClient
    from rootsign.errors import RecordPersistenceError
    from app.tools.audit import execute_audited

    original = JsonlIngestClient._append_line

    def failing_append(self, session_id, record, *, do_fsync):
        if record["event_type"] == failed_event:
            raise OSError("Synthetic storage failure")

        return original(
            self, session_id, record, do_fsync=do_fsync
        )

    monkeypatch.setattr(
        JsonlIngestClient, "_append_line", failing_append
    )

    handler = AsyncMock(return_value={"status": "mocked"})

    with pytest.raises(RecordPersistenceError):
        await execute_audited(
            tool_name="send_email",
            handler=handler,
            arguments={},
            user_id=uuid4(),
            thread_id=uuid4(),
            run_id=uuid4(),
            approval_id=uuid4(),
        )

    assert handler.await_count == expected_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("audit_mode", [True], indirect=True)
async def test_audit_concurrent_tenant_isolation(audit_mode):
    import asyncio
    from app.tools.audit import execute_audited

    identities = [
        (uuid4(), uuid4(), uuid4()),
        (uuid4(), uuid4(), uuid4()),
    ]

    async def handler(query):
        await asyncio.sleep(0.05)
        return query

    results = await asyncio.gather(*[
        execute_audited(
            tool_name="search_knowledge_base",
            handler=handler,
            arguments={"query": f"PRIVATE_QUERY_{index}"},
            user_id=user_id,
            thread_id=thread_id,
            run_id=run_id,
        )
        for index, (user_id, thread_id, run_id)
        in enumerate(identities)
    ])

    assert results == ["PRIVATE_QUERY_0", "PRIVATE_QUERY_1"]

    _, directory, before = audit_mode
    files = set(directory.glob("*.jsonl")) - before

    assert len(files) == 2

    for path in files:
        evidence = path.read_text(encoding="utf-8")

        matches = [
            identity for identity in identities
            if str(identity[0]) in evidence
        ]

        assert len(matches) == 1

        for value in matches[0]:
            assert str(value) in evidence

        for identity in identities:
            if identity != matches[0]:
                for value in identity:
                    assert str(value) not in evidence

        assert "PRIVATE_QUERY_" not in evidence


@pytest.mark.asyncio
@pytest.mark.parametrize("audit_mode", [True], indirect=True)
async def test_audit_tamper_detection(audit_mode, tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path
    from app.tools.audit import execute_audited

    user_id = uuid4()
    thread_id = uuid4()
    run_id = uuid4()

    await execute_audited(
        tool_name="search_knowledge_base",
        handler=AsyncMock(return_value="private result"),
        arguments={},
        user_id=user_id,
        thread_id=thread_id,
        run_id=run_id,
    )

    assert_audit(
        audit_mode,
        user_id=user_id,
        thread_id=thread_id,
        run_id=run_id,
        tool_name="search_knowledge_base",
        forbidden=["private result"],
    )

    _, directory, before = audit_mode
    original = (set(directory.glob("*.jsonl")) - before).pop()

    records = [
        json.loads(line)
        for line in original.read_text(encoding="utf-8").splitlines()
    ]

    action = next(
        record for record in records
        if record["event_type"] == "ACTION_RECORD"
    )

    action["input_redacted"]["kwargs"]["run_id"] = str(uuid4())

    tampered = tmp_path / "tampered.jsonl"
    tampered.write_text(
        "\n".join(json.dumps(record) for record in records) + "\n",
        encoding="utf-8",
    )

    cli = Path(sys.executable).with_name(
        "rootsign.exe" if sys.platform == "win32" else "rootsign"
    )

    verification = subprocess.run(
        [str(cli), "verify", "--local", str(tampered)],
        capture_output=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )

    assert verification.returncode == 1
    assert "TAMPERED" in verification.stdout

    assert_audit(
        audit_mode,
        user_id=user_id,
        thread_id=thread_id,
        run_id=run_id,
        tool_name="search_knowledge_base",
        forbidden=["private result"],
    )
