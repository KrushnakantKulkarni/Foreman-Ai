import datetime as demo_datetime
import json
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from langchain_core.messages import ToolMessage
from sqlalchemy import func, select

from app.agents.graph import compile_agent_graph
from app.api.deps import get_current_user
from app.api.routes import threads
from app.checkpointer.postgres_saver import setup_checkpointer
from app.core.config import settings
from app.db.models import Agent, Approval, Document, Thread, UsageLog, User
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
    records = [json.loads(line) for line in evidence.splitlines()]
    assert sum(record.get("event_type") == "ACTION_RECORD" for record in records) == 1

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

    vector = [1.0] + [0.0] * 1535
    document_id = None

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
    async def delayed_proposal(*args, **kwargs):
        import asyncio
        from app.db.session import engine as app_engine
        assert app_engine.sync_engine.pool.checkedout() == 0
        await asyncio.sleep(0.02)
        return gateway.chat.return_value
    gateway.chat.side_effect = delayed_proposal

    synthesis_gateway = AsyncMock(spec=LLMGateway)
    async def synthesize(*args, **kwargs):
        from app.db.session import engine as app_engine
        assert app_engine.sync_engine.pool.checkedout() == 0
        return synthesis_gateway.chat.return_value
    synthesis_gateway.chat.return_value = LLMResponse(
        content="Owned knowledge supports this answer [S1].", model="mock-model",
        usage=Usage(prompt_tokens=12, completion_tokens=8, total_tokens=20),
    )
    synthesis_gateway.chat.side_effect = synthesize

    embedder = AsyncMock(return_value=vector)
    async def embed_query(query):
        from app.db.session import engine as app_engine
        assert app_engine.sync_engine.pool.checkedout() == 0
        return vector
    embedder.side_effect = embed_query

    def make_rag_tool(api_key):
        return RAGTool(
            api_key=api_key,
            embedder=embedder,
        )

    monkeypatch.setattr(settings, "openai_api_key", "test-key")
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "anthropic_api_key", "test-anthropic-key")
    monkeypatch.setattr(settings, "llm_model", "mock-model")
    monkeypatch.setattr(threads, "AnthropicAdapter", lambda **kwargs: gateway if kwargs.get("allowed_tools") else synthesis_gateway)
    monkeypatch.setattr(
        threads, "RAGTool", make_rag_tool, raising=False
    )

    app.dependency_overrides[get_current_user] = lambda: user_id

    try:
        from app.api.routes import documents as document_routes
        monkeypatch.setattr(document_routes.settings, "openai_api_key", "test-key")
        async def mock_document_embeddings(texts, **kwargs):
            return [vector for _ in texts]
        monkeypatch.setattr(document_routes, "embed_texts", mock_document_embeddings)
        uploaded = await client.post(
            "/documents", files={"file": ("owned.txt", b"Owned knowledge", "text/plain")}
        )
        assert uploaded.status_code == 201
        upload_id = uploaded.json()["id"]
        embedded = await client.post(f"/documents/{upload_id}/embed")
        assert embedded.status_code == 200 and embedded.json()["status"] == "ready"
        async with setup_and_teardown_db() as session:
            document_id = await session.scalar(select(Document.id).where(Document.upload_id == UUID(upload_id)))
        response = await client.post(
            f"/threads/{thread_id}/invoke",
            json={"message": "Search knowledge"},
            headers={"Idempotency-Key": "rag-replay-key"},
        )
        replay = await client.post(
            f"/threads/{thread_id}/invoke",
            json={"message": "Search knowledge"},
            headers={"Idempotency-Key": "rag-replay-key"},
        )
        assert replay.status_code == 200 and replay.json() == response.json()
        gateway.chat.side_effect = None
        gateway.chat.return_value = LLMResponse(
            content="A plain follow-up.", model="mock-model",
            usage=Usage(prompt_tokens=7, completion_tokens=3, total_tokens=10),
        )
        followup = await client.post(
            f"/threads/{thread_id}/invoke", json={"message": "Continue"},
            headers={"Idempotency-Key": "rag-followup-key"},
        )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 200
    assert response.json()["status"] == "idle"
    assert response.json()["assistant_response"] == "Owned knowledge supports this answer [S1]."
    assert followup.status_code == 200
    assert followup.json()["assistant_response"] == "A plain follow-up."
    assert "sources" not in followup.json()
    assert response.json()["sources"] == [{
        "reference": "[S1]", "chunk_id": str(document_id),
        "upload_id": upload_id, "filename": "owned.txt", "page_number": None, "chunk_index": 0,
    }]
    async with setup_and_teardown_db() as session:
        usage_rows = (await session.scalars(
            select(UsageLog).where(UsageLog.user_id == user_id).order_by(UsageLog.created_at)
        )).all()
        assert sorted((row.provider, row.model, row.input_tokens, row.output_tokens) for row in usage_rows) == [
            ("anthropic", "mock-model", 7, 3),
            ("anthropic", "mock-model", 10, 5), ("anthropic", "mock-model", 12, 8),
        ]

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
    roots = [span for span in spans if span.name == "foreman.invoke"]
    generations = [span for span in spans if span.name == "llm.chat"]
    observations = {span.name: span for span in spans}

    expected = {
        "foreman.invoke",
        "llm.chat",
        "search_knowledge_base",
    }

    assert expected.issubset(observations)

    root = roots[0]
    generation = generations[0]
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
        response.json()["run_id"],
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

        message = next(message for message in reversed(snapshot.values["messages"])
                       if isinstance(message, ToolMessage) and message.tool_call_id == "rag-call-1")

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

    assert gateway.chat.await_count == 2
    synthesis_gateway.chat.assert_awaited_once()
    embedder.assert_awaited_once_with("knowledge")

    assert_audit(
        audit_mode,
        user_id=user_id,
        thread_id=thread_id,
        run_id=response.json()["run_id"],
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
@pytest.mark.parametrize("audit_mode", [True], indirect=True)
@pytest.mark.parametrize("case", ["provider-failure", "invalid-citation", "sql-failure", "empty",
                                  "disable-query", "disable-synthesis", "retrieval-close", "sql-and-close",
                                  "query-meter-close", "synthesis-meter-close", "provider-and-checkpointer-close"])
async def test_rag_http_accounts_available_usage_without_replay(
    client, db_session, monkeypatch, audit_mode, case, mock_redis_admission,
):
    from types import SimpleNamespace
    import httpx
    from openai import APIError
    from sqlalchemy import event

    from app.auth.tokens import create_access_token
    from app.db.models import FeatureFlag, IdempotencyKey
    from app.db.session import engine
    from app.llm import anthropic_adapter, embeddings, metering
    from app.core import rate_limiter
    from app.documents.ingestion import resource_admission_blocked
    from tests.unit.test_embeddings import item, reply

    query = "PRIVATE_HTTP_RAG_QUERY_843"
    content = "PRIVATE_HTTP_DOCUMENT_192"
    secret = "PRIVATE_HTTP_PROVIDER_ERROR_672"
    credential = "test-only-private-embedding-key"
    provider_failed = case in {"provider-failure", "provider-and-checkpointer-close"}
    sql_failed = case in {"sql-failure", "sql-and-close"}
    retrieval_close_failed = case in {"retrieval-close", "sql-and-close"}
    cleanup_failed = retrieval_close_failed or case in {
        "query-meter-close", "synthesis-meter-close", "provider-and-checkpointer-close",
    }
    unknown = provider_failed or cleanup_failed
    vector = [0.625] + [0] * 1535
    user = User(email=f"{uuid4()}@example.test", password_hash="test", is_owner=True)
    db_session.add(user)
    await db_session.flush()
    agent = Agent(user_id=user.id, name="RAG", instructions="Use evidence.",
                  allowed_tools=["search_knowledge_base"])
    db_session.add(agent)
    await db_session.flush()
    thread = Thread(user_id=user.id, agent_id=agent.id, status="idle")
    db_session.add_all([thread, Document(
        user_id=user.id, filename="private.txt", content=content,
        embedding=None if case == "empty" else vector,
    )])
    await db_session.commit()
    user_id, thread_id = user.id, thread.id

    proposal = SimpleNamespace(type="tool_use", name="search_knowledge_base",
                               id="rag-failure-call", input={"query": query})
    invalid_answer = SimpleNamespace(type="text", text="Evidence [S1] and [S_2].")
    from tests.integration.test_budget_http import raw_resource
    responses = iter([
        SimpleNamespace(content=[block], model="claude-3-haiku", usage=SimpleNamespace(input_tokens=10, output_tokens=5))
        for block in (proposal, invalid_answer)
    ])
    async def disable():
        from app.db.session import AsyncSessionLocal
        from sqlalchemy import update
        async with AsyncSessionLocal.begin() as session:
            await session.execute(update(FeatureFlag).where(FeatureFlag.name == "INVOKES_ENABLED").values(enabled=False))

    async def chat(**kwargs):
        if case == "disable-query":
            await disable()
        return next(responses)

    native = AsyncMock(side_effect=chat)
    native_close = AsyncMock()
    monkeypatch.setattr(anthropic_adapter, "AsyncAnthropic",
                        lambda **_: SimpleNamespace(messages=raw_resource(SimpleNamespace(create=native), "anthropic"),
                                                    close=native_close))
    async def provide_embedding(**kwargs):
        assert engine.pool.checkedout() == 0
        if case == "disable-synthesis":
            await disable()
        return reply([item(0, vector)], {"prompt_tokens": 11})

    embed = AsyncMock(side_effect=provide_embedding)
    if provider_failed:
        embed.side_effect = APIError(
            secret, httpx.Request("POST", "https://example.invalid"), body=None,
        )
    embedding_sdk = SimpleNamespace(
        embeddings=SimpleNamespace(with_raw_response=SimpleNamespace(create=embed)),
        close=AsyncMock(),
    )
    monkeypatch.setattr(embeddings, "AsyncOpenAI", lambda **_: embedding_sdk)
    monkeypatch.setattr(settings, "openai_api_key", credential)
    monkeypatch.setattr(settings, "anthropic_api_key", "test-only-chat-key")
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_model", "claude-3-haiku")

    def fail_close(resource):
        original_close = resource.close

        async def close():
            await original_close()
            raise OSError(secret)

        resource.close = close
        return resource

    if retrieval_close_failed:
        make_session = threads.AsyncSessionLocal
        monkeypatch.setattr(threads, "AsyncSessionLocal", lambda: fail_close(make_session()))
    if case in {"query-meter-close", "synthesis-meter-close"}:
        make_session = metering.AsyncSessionLocal
        session_index = iter(range(3))

        def metering_session():
            session = make_session()
            return fail_close(session) if next(session_index) == (1 if case == "query-meter-close" else 2) else session

        monkeypatch.setattr(metering, "AsyncSessionLocal", metering_session)
    if case == "provider-and-checkpointer-close":
        make_checkpointer = threads.get_checkpointer
        monkeypatch.setattr(threads, "get_checkpointer", lambda: fail_close(make_checkpointer()))

    headers = {"Authorization": f"Bearer {create_access_token(user_id)}",
               "Idempotency-Key": "failed-rag-http"}
    path = f"/threads/{thread_id}/invoke"
    payload = {"message": "Search my documents."}
    def fail_retrieval(conn, cursor, statement, parameters, context, executemany):
        return ("SELECT 1 / 0", {}) if "FROM documents d" in statement else (statement, parameters)

    if sql_failed:
        event.listen(engine.sync_engine, "before_cursor_execute", fail_retrieval, retval=True)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url=str(client.base_url),
        ) as http:
            response = await http.post(path, headers=headers, json=payload)
            assert response.status_code == {
                "provider-failure": 503, "sql-failure": 503, "invalid-citation": 500, "empty": 200,
                "disable-query": 503, "disable-synthesis": 503, "retrieval-close": 503, "sql-and-close": 503,
                "query-meter-close": 503, "synthesis-meter-close": 503, "provider-and-checkpointer-close": 503,
            }[case]
            if case.startswith("disable-"):
                assert response.json()["code"] == "invokes_disabled"
            if provider_failed or sql_failed:
                code = "provider" if provider_failed else "database"
                assert response.json()["code"] == f"knowledge_search_{code}_failed"
            elif cleanup_failed:
                assert response.json()["code"] == "resource_cleanup_unconfirmed"
            assert secret not in response.text and credential not in response.text
            replay = await http.post(path, headers=headers, json=payload)
            if case == "empty":
                assert response.json()["sources"] == []
                assert replay.status_code == 200 and replay.json() == response.json()
            else:
                assert (replay.status_code, replay.json()["code"]) == (409, "idempotency_outcome_unknown" if unknown else "idempotency_failed")
    finally:
        if sql_failed:
            event.remove(engine.sync_engine, "before_cursor_execute", fail_retrieval)

    assert native.await_count == (2 if case in {"invalid-citation", "synthesis-meter-close"} else 1)
    assert native_close.await_count == (2 if case == "disable-synthesis" else native.await_count)
    assert resource_admission_blocked.is_set() is cleanup_failed
    releases = [command for command in mock_redis_admission.await_args_list
                if command.args[1] == rate_limiter.RELEASE_LEASE_SCRIPT]
    assert len(releases) == (0 if cleanup_failed else 1)
    assert [tool["name"] for tool in native.await_args_list[0].kwargs["tools"]] == ["search_knowledge_base"]
    if case == "invalid-citation":
        assert "tools" not in native.await_args_list[1].kwargs
    if case == "disable-query":
        embed.assert_not_awaited()
    else:
        embed.assert_awaited_once()
        assert embed.await_args.kwargs["input"] == [query]
    embedding_sdk.close.assert_awaited_once()

    usage = (await db_session.scalars(select(UsageLog).where(
        UsageLog.user_id == user_id, UsageLog.provider == "openai",
    ))).all()
    if provider_failed or retrieval_close_failed or case == "disable-query":
        assert usage == []
    else:
        from decimal import Decimal
        entry, = usage
        assert (entry.agent_id, entry.model, entry.input_tokens, entry.output_tokens, entry.cost_usd) == (
            agent.id, embeddings.MODEL, 11, 0, Decimal("0.000000"),
        )
    await db_session.refresh(thread)
    record = (await db_session.scalars(select(IdempotencyKey).where(
        IdempotencyKey.thread_id == thread_id, IdempotencyKey.user_id == user_id,
    ))).one()
    if case == "empty":
        assert (thread.status, thread.execution_outcome) == ("idle", "completed")
        assert record.status == "completed" and record.response_body == response.json()
    else:
        assert (thread.status, thread.execution_outcome, thread.execution_error_code) == (
            "blocked", "outcome_unknown" if unknown else "failed", "execution_failed",
        )
        assert record.status == thread.execution_outcome and record.response_body is None
    assert record.run_id == thread.run_id
    from app.db.models import BudgetReservation
    ledger = (await db_session.scalars(select(BudgetReservation).where(
        BudgetReservation.operation_id == thread.run_id,
    ).order_by(BudgetReservation.created_at))).all()
    expected = [("chat", "settled")]
    if case != "disable-query":
        expected.append(("query", "reserved" if provider_failed else "settled"))
    if case in {"invalid-citation", "synthesis-meter-close"}:
        expected.append(("synthesis", "settled"))
    assert [(row.operation_kind, row.status) for row in ledger] == expected
    assert all(row.user_id == user_id and row.operation_index == 0 for row in ledger)
    cp = await setup_checkpointer()
    try:
        graph = compile_agent_graph(cp.saver)
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(thread_id)}})
        assert snapshot.values["run_id"] == str(thread.run_id)
        assert snapshot.values["rag_sources"] == []
    finally:
        await cp.close()

    assert_audit(
        audit_mode, user_id=user_id, thread_id=thread_id, run_id=thread.run_id,
        tool_name="search_knowledge_base",
        forbidden=[query, content, secret, credential, "test-only-chat-key", "0.625"],
    )
    _, directory, before = audit_mode
    path, = set(directory.glob("*.jsonl")) - before
    action, = [row for row in map(json.loads, path.read_text(encoding="utf-8").splitlines())
               if row.get("event_type") == "ACTION_RECORD"]
    assert (action["output_hash"] is None) == (
        provider_failed or sql_failed or retrieval_close_failed or case in {"disable-query", "query-meter-close"}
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
            "email_deliveries": [{
                "approval_id": str(approval_id),
                "delivery_mode": "simulated",
                "delivery_outcome": "simulated" if decision else "rejected",
            }],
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
async def test_audited_rag_failure_keeps_private_markers_out(audit_mode):
    from app.tools.audit import execute_audited
    marker = "PRIVATE_RAG_PROVIDER_FAILURE_9A72"
    handler = AsyncMock(side_effect=RuntimeError(marker))
    identities = (uuid4(), uuid4(), uuid4())
    with pytest.raises(RuntimeError, match=marker):
        await execute_audited(
            tool_name="search_knowledge_base", handler=handler,
            arguments={"query": "PRIVATE_RAG_QUERY_81F0"},
            user_id=identities[0], thread_id=identities[1], run_id=identities[2],
        )
    handler.assert_awaited_once()
    _, directory, before = audit_mode
    files = set(directory.glob("*.jsonl")) - before
    assert len(files) == 1
    evidence = files.pop().read_text(encoding="utf-8")
    for value in (*identities, marker, "PRIVATE_RAG_QUERY_81F0"):
        if value in identities:
            assert str(value) in evidence
        else:
            assert value not in evidence
    assert evidence.count('"event_type":"ACTION_RECORD"') == 1
    assert_audit(
        audit_mode, user_id=identities[0], thread_id=identities[1],
        run_id=identities[2], tool_name="search_knowledge_base",
        forbidden=[marker, "PRIVATE_RAG_QUERY_81F0"],
    )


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
