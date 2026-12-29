from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from tests.integration.test_budget_http import raw_resource
from sqlalchemy import select

from app.agents import execution
from app.api.routes import threads
from app.auth.tokens import create_access_token
from app.core.config import settings
from app.db.models import Approval, BudgetReservation, Thread, ToolCall, User, UsageLog
from app.llm import anthropic_adapter
from app.llm.models import LLMResponse, Usage


EMAIL_ARGS = {
    "to": "demo@example.com",
    "subject": "Foreman integration",
    "body": "Simulated email only.",
}


@pytest.fixture
async def owned_api_thread(client, db_session, provider_clients):
    user = User(
        email=f"{uuid4()}@example.com",
        password_hash="test-only",
        is_owner=True,
    )

    db_session.add(user)
    await db_session.commit()

    headers = {
        "Authorization": f"Bearer {create_access_token(user.id)}",
        "Idempotency-Key": str(uuid4()),
    }

    agent = await client.post(
        "/agents",
        headers=headers,
        json={
            "name": "Anthropic Integration",
            "instructions": "Answer briefly.",
            "allowed_tools": ["send_email"],
        },
    )

    assert agent.status_code == 201, agent.text

    thread = await client.post(
        "/threads",
        headers=headers,
        json={"agent_id": agent.json()["id"]},
    )

    assert thread.status_code == 201, thread.text

    return headers, UUID(thread.json()["id"])


@pytest.fixture
def provider_clients(monkeypatch):
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
    monkeypatch.setattr(settings, "openai_api_key", None)
    monkeypatch.setattr(settings, "llm_model", "claude-3-haiku")

    sdk = Mock()
    sdk.close = AsyncMock()
    sdk.messages.create = AsyncMock()
    raw_resource(sdk.messages, "anthropic")

    anthropic = Mock(return_value=sdk)
    openai = Mock()

    monkeypatch.setattr(
        anthropic_adapter, "AsyncAnthropic", anthropic
    )
    monkeypatch.setattr(threads, "OpenAIAdapter", openai)

    yield anthropic, sdk, openai

    assert sdk.close.await_count == anthropic.call_count
    assert sdk.close.call_count == sdk.close.await_count


def native_response(*blocks):
    return SimpleNamespace(
        content=list(blocks),
        model="claude-3-haiku",
        usage=SimpleNamespace(
            input_tokens=10,
            output_tokens=5,
        ),
    )


@pytest.mark.parametrize("setting,value,status,code", [
    ("owner_daily_budget_microusd", 1, 429, "user_budget_exceeded"),
    ("platform_daily_budget_microusd", 1, 429, "platform_budget_exceeded"),
    ("llm_model", "unpriced-model", 503, "budget_pricing_unavailable"),
])
async def test_paid_admission_denial(client, db_session, owned_api_thread, provider_clients,
                                     monkeypatch, setting, value, status, code):
    from app.db.models import BudgetReservation
    headers, thread_id = owned_api_thread
    monkeypatch.setattr(settings, setting, value)
    response = await client.post(f"/threads/{thread_id}/invoke", headers=headers, json={"message": "private prompt"})
    assert (response.status_code, response.json()["code"]) == (status, code)
    assert "private prompt" not in response.text
    provider_clients[1].messages.create.assert_not_awaited()
    assert (await db_session.scalars(select(BudgetReservation))).all() == []


async def test_kill_switch_before_initial_chat_and_oversized_http(
    client, db_session, owned_api_thread, provider_clients,
):
    from sqlalchemy import update
    from app.db.models import BudgetReservation, FeatureFlag

    headers, thread_id = owned_api_thread
    # 1. Kill switch disabled before initial chat denied with 503 invokes_disabled.
    await db_session.execute(update(FeatureFlag).where(FeatureFlag.name == "INVOKES_ENABLED").values(enabled=False))
    await db_session.commit()
    disabled = await client.post(
        f"/threads/{thread_id}/invoke",
        headers={**headers, "Idempotency-Key": "switch-before-chat"},
        json={"message": "hello"},
    )
    assert (disabled.status_code, disabled.json()["code"]) == (503, "invokes_disabled")
    provider_clients[1].messages.create.assert_not_awaited()
    assert (await db_session.scalars(select(BudgetReservation))).all() == []

    # 2. Oversized UTF-8 outbound envelope (> 65536 bytes) denied before dispatch.
    await db_session.execute(update(FeatureFlag).where(FeatureFlag.name == "INVOKES_ENABLED").values(enabled=True))
    await db_session.commit()
    oversized = await client.post(
        f"/threads/{thread_id}/invoke",
        headers={**headers, "Idempotency-Key": "oversized-utf8"},
        json={"message": "\U0001f600" * 17000},
    )
    assert (oversized.status_code, oversized.json()["code"]) == (422, "provider_request_too_large")
    provider_clients[1].messages.create.assert_not_awaited()
    assert (await db_session.scalars(select(BudgetReservation))).all() == []


async def test_budget_cleanup_unconfirmed_marks_execution_outcome_unknown(
    client, db_session, owned_api_thread, provider_clients, monkeypatch,
):
    from sqlalchemy.ext.asyncio import AsyncSession
    from app.core import budget
    from app.db.models import BudgetReservation, IdempotencyKey

    headers, thread_id = owned_api_thread
    headers = {**headers, "Idempotency-Key": "cleanup-unconfirmed-chat"}
    provider_clients[1].messages.create.return_value = native_response(SimpleNamespace(type="text", text="ok"))
    settle = budget.settle

    async def fail_close(*args):
        original_close = AsyncSession.close
        async def broken_close(session):
            await original_close(session)
            raise ConnectionError("private-cleanup-error")
        with monkeypatch.context() as patch:
            patch.setattr(AsyncSession, "close", broken_close)
            return await settle(*args)

    monkeypatch.setattr(budget, "settle", fail_close)
    response = await client.post(f"/threads/{thread_id}/invoke", headers=headers, json={"message": "hello"})
    assert (response.status_code, response.json()["code"]) == (503, "budget_reservation_uncertain")
    assert "private-cleanup-error" not in response.text
    thread = await db_session.get(Thread, thread_id, populate_existing=True)
    assert (thread.status, thread.execution_outcome) == ("blocked", "outcome_unknown")
    record = (await db_session.scalars(select(IdempotencyKey))).one()
    assert record.status == "outcome_unknown"
    reservation = (await db_session.scalars(select(BudgetReservation))).one()
    assert reservation.status == "settled"




async def assert_metered_usage(
    db_session, thread_id, provider, expected_count=1
):
    thread = await db_session.get(Thread, thread_id)
    assert thread is not None

    records = (
        await db_session.scalars(
            select(UsageLog).where(
                UsageLog.agent_id == thread.agent_id
            )
        )
    ).all()

    assert len(records) == expected_count, (
        f"Expected {expected_count} usage records, "
        f"found {len(records)}"
    )

    for record in records:
        assert record.user_id == thread.user_id
        assert record.agent_id == thread.agent_id
        assert record.provider == provider
        assert record.model == ("claude-3-haiku" if provider == "anthropic" else "mock-model")
        assert record.input_tokens == 10
        assert record.output_tokens == 5
        assert float(record.cost_usd) == pytest.approx(0.000009 if provider == "anthropic" else 0.0002)


@pytest.mark.asyncio
async def test_anthropic_text_invoke(
    client, db_session, owned_api_thread, provider_clients
):
    headers, thread_id = owned_api_thread
    anthropic, sdk, openai = provider_clients

    sdk.messages.create.return_value = native_response(
        SimpleNamespace(type="text", text="Hello from Anthropic")
    )

    url = f"/threads/{thread_id}/invoke"
    payload = {"message": "Hello"}

    response = await client.post(
        url, headers=headers, json=payload
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "idle"
    assert response.json()["assistant_response"] == "Hello from Anthropic"

    await assert_metered_usage(db_session, thread_id, "anthropic")

    replay = await client.post(
        url, headers=headers, json=payload
    )

    assert replay.status_code == 200
    assert replay.json() == response.json()

    anthropic.assert_called_once()
    sdk.messages.create.assert_awaited_once()
    assert sdk.messages.create.await_args.kwargs["system"] == "Answer briefly."
    openai.assert_not_called()

    await assert_metered_usage(
        db_session, thread_id, "anthropic"
    )


@pytest.mark.parametrize("overrides,expected_status,expected_microusd", [
    ({}, "settled", 4),
    ({"speed": "fast"}, "uncertain", None),
    ({"inference_geo": "us"}, "uncertain", None),
    ({"cache_creation_input_tokens": 1, "cache_creation": {
        "ephemeral_1h_input_tokens": 0, "ephemeral_5m_input_tokens": 1,
    }}, "uncertain", None),
    ({"output_tokens_details": {"thinking_tokens": 5}}, "uncertain", None),
    ({"iterations": []}, "uncertain", None),
])
async def test_anthropic_live_usage_shape_settlement(
    client, db_session, owned_api_thread, provider_clients, monkeypatch,
    overrides, expected_status, expected_microusd,
):
    headers, thread_id = owned_api_thread
    _, sdk, openai = provider_clients
    model = "claude-haiku-5-5"
    monkeypatch.setattr(settings, "llm_model", model)
    # Billing metadata captured in staging, with synthetic parsed text for the HTTP path.
    usage = {
        "input_tokens": 18,
        "output_tokens": 4,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "cache_creation": {"ephemeral_1h_input_tokens": 0, "ephemeral_5m_input_tokens": 0},
        "inference_geo": "global",
        "service_tier": "standard",
        "speed": "standard",
        "output_tokens_details": {"thinking_tokens": 0},
        **overrides,
    }
    parsed = SimpleNamespace(
        model=model,
        content=[SimpleNamespace(type="text", text="ok")],
        usage=SimpleNamespace(input_tokens=18, output_tokens=4),
    )
    raw_create = AsyncMock(return_value=SimpleNamespace(
        http_response=Mock(json=Mock(return_value={"container": None, "model": model, "usage": usage})),
        parse=AsyncMock(return_value=parsed),
    ))
    sdk.messages.with_raw_response.create = raw_create

    response = await client.post(f"/threads/{thread_id}/invoke", headers=headers, json={"message": "hello"})

    assert response.status_code == 200, response.text
    raw_create.assert_awaited_once()
    openai.assert_not_called()
    reservation = (await db_session.scalars(select(BudgetReservation))).one()
    assert (reservation.status, reservation.settled_microusd) == (expected_status, expected_microusd)
    assert reservation.reserved_microusd > 4
    assert (reservation.settled_at is None) == (expected_status == "uncertain")
    recorded = (await db_session.scalars(select(UsageLog))).one()
    assert (recorded.input_tokens, recorded.output_tokens) == (18, 4)


@pytest.mark.asyncio
async def test_openai_provider_compatibility(
    client, db_session, owned_api_thread, provider_clients, monkeypatch
):
    headers, thread_id = owned_api_thread
    anthropic, sdk, openai = provider_clients

    monkeypatch.setattr(settings, "llm_provider", "openai")
    monkeypatch.setattr(settings, "openai_api_key", "test-openai-key")

    thread = await db_session.get(Thread, thread_id)
    correction = await client.patch(f"/agents/{thread.agent_id}", headers=headers, json={"allowed_tools": []})
    assert correction.status_code == 200

    gateway = AsyncMock()
    gateway.chat.return_value = LLMResponse(
        content="Hello from OpenAI",
        model="mock-model",
        provider="openai",
        usage=Usage(
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
        ),
    )

    openai.return_value = gateway

    response = await client.post(
        f"/threads/{thread_id}/invoke",
        headers=headers,
        json={"message": "Hello"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["assistant_response"] == "Hello from OpenAI"

    openai.assert_called_once_with(api_key="test-openai-key")
    gateway.chat.assert_awaited_once()
    messages = gateway.chat.await_args.args[0].messages
    assert [(m.role, m.content) for m in messages] == [
        ("system", "Answer briefly."), ("user", "Hello")
    ]
    anthropic.assert_not_called()

    await assert_metered_usage(
        db_session, thread_id, "openai"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["anthropic", "openai"])
async def test_selected_provider_key_required(
    client, db_session, owned_api_thread,
    provider_clients, monkeypatch, provider
):
    headers, thread_id = owned_api_thread
    anthropic, sdk, openai = provider_clients

    monkeypatch.setattr(settings, "llm_provider", provider)

    monkeypatch.setattr(
        settings,
        "anthropic_api_key",
        None if provider == "anthropic" else "other-key",
    )

    monkeypatch.setattr(
        settings,
        "openai_api_key",
        None if provider == "openai" else "other-key",
    )

    if provider == "openai":
        thread = await db_session.get(Thread, thread_id)
        correction = await client.patch(f"/agents/{thread.agent_id}", headers=headers, json={"allowed_tools": []})
        assert correction.status_code == 200

    response = await client.post(
        f"/threads/{thread_id}/invoke",
        headers=headers,
        json={"message": "Hello"},
    )

    assert response.status_code == 503, response.text
    assert response.json()["code"] == "llm_not_configured"

    anthropic.assert_not_called()
    openai.assert_not_called()

    thread = await db_session.get(Thread, thread_id)

    assert thread.status == "idle"
    assert thread.run_id is None

    await assert_metered_usage(
        db_session, thread_id, provider, expected_count=0
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [True, False])
async def test_native_email_approval_lifecycle(
    client, db_session, owned_api_thread,
    provider_clients, monkeypatch, decision
):
    headers, thread_id = owned_api_thread
    anthropic, sdk, openai = provider_clients

    sdk.messages.create.return_value = native_response(
        SimpleNamespace(
            type="tool_use",
            id="toolu_native_email_001",
            name="send_email",
            input=EMAIL_ARGS.copy(),
        )
    )

    original_get_tool = execution.get_tool

    handler = AsyncMock(
        wraps=original_get_tool("send_email").handler
    )

    def get_test_tool(name):
        tool = original_get_tool(name)

        if name == "send_email":
            return replace(tool, handler=handler)

        return tool

    monkeypatch.setattr(execution, "get_tool", get_test_tool)

    invoked = await client.post(
        f"/threads/{thread_id}/invoke",
        headers=headers,
        json={"message": "Send a simulated email"},
    )

    assert invoked.status_code == 200, invoked.text

    result = invoked.json()

    assert result["status"] == "waiting_approval"
    assert len(result["approval_ids"]) == 1

    await assert_metered_usage(db_session, thread_id, "anthropic")

    handler.assert_not_awaited()

    approval_id = UUID(result["approval_ids"][0])

    approval = await db_session.get(Approval, approval_id)
    call = await db_session.get(ToolCall, approval.tool_call_id)

    assert approval.status == "pending"
    assert approval.executed_at is None
    assert approval.execution_started_at is None
    assert call.arguments == EMAIL_ARGS
    assert call.result is None

    thread = await db_session.get(Thread, thread_id)
    deletion = await client.delete(f"/agents/{thread.agent_id}", headers=headers)
    assert deletion.status_code == 409
    assert deletion.json()["code"] == "agent_has_threads"
    await db_session.refresh(approval)
    await db_session.refresh(call)
    assert approval.status == "pending" and call.arguments == EMAIL_ARGS

    tools = sdk.messages.create.call_args.kwargs["tools"]

    assert [tool["name"] for tool in tools] == ["send_email"]

    resume_headers = {
        **headers,
        "Idempotency-Key": str(uuid4()),
    }

    payload = {
        "run_id": result["run_id"],
        "approval_ids": result["approval_ids"],
        "decision": decision,
    }

    url = f"/threads/{thread_id}/resume"

    if not decision:
        monkeypatch.setattr(settings, "llm_provider", "openai")
        blocked = await client.post(url, headers=resume_headers, json={**payload, "decision": True})
        assert blocked.status_code == 409
        assert blocked.json()["code"] == "unsupported_agent_tools"
        handler.assert_not_awaited()

    resumed = await client.post(
        url,
        headers=resume_headers,
        json=payload,
    )

    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "idle"
    assert resumed.json()["approval_decision"] is decision

    await assert_metered_usage(db_session, thread_id, "anthropic")

    replay = await client.post(
        url,
        headers=resume_headers,
        json=payload,
    )

    assert replay.status_code == 200, replay.text
    assert replay.json() == resumed.json()

    await db_session.refresh(approval)
    await db_session.refresh(call)

    thread = await db_session.get(Thread, thread_id)
    await db_session.refresh(thread)

    assert thread.status == "idle"
    assert approval.decided_at is not None

    if decision:
        handler.assert_awaited_once_with(**EMAIL_ARGS)
        assert approval.status == "approved"
        assert approval.execution_started_at is not None
        assert approval.executed_at is not None
        assert call.result["status"] == "mocked"
    else:
        handler.assert_not_awaited()
        assert approval.status == "rejected"
        assert approval.execution_started_at is None
        assert approval.executed_at is None
        assert call.result is None

    anthropic.assert_called_once()
    sdk.messages.create.assert_awaited_once()
    openai.assert_not_called()

    await assert_metered_usage(
        db_session, thread_id, "anthropic"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name, arguments",
    [
        ("unknown_tool", EMAIL_ARGS),
        ("search_knowledge_base", {"query": "private data"}),
        ("send_email", {"to": "PRIVATE_PROVIDER_DATA"}),
        ("send_email", {**EMAIL_ARGS, "user_id": "foreign-user"}),
    ],
)
async def test_invalid_provider_proposal_fails_closed(
    client, db_session, owned_api_thread,
    provider_clients, monkeypatch, tool_name, arguments
):
    from httpx import ASGITransport, AsyncClient
    from app.main import app
    from app.db.models import IdempotencyKey

    headers, thread_id = owned_api_thread
    anthropic, sdk, openai = provider_clients

    sdk.messages.create.return_value = native_response(
        SimpleNamespace(
            type="tool_use",
            id="toolu_invalid_001",
            name=tool_name,
            input=arguments.copy(),
        )
    )

    handler_lookup = Mock(wraps=execution.get_tool)
    monkeypatch.setattr(execution, "get_tool", handler_lookup)

    url = f"/threads/{thread_id}/invoke"
    payload = {"message": "Test invalid proposal"}

    transport = ASGITransport(
        app=app,
        raise_app_exceptions=False,
    )

    async with AsyncClient(
        transport=transport,
        base_url="http://test",
    ) as error_client:
        response = await error_client.post(
            url,
            headers=headers,
            json=payload,
        )

        assert response.status_code == 500, response.text
        assert "PRIVATE_PROVIDER_DATA" not in response.text
        assert "Unexpected tool proposal" not in response.text
        assert "Invalid tool arguments" not in response.text

        thread = await db_session.get(Thread, thread_id)

        assert thread.status == "blocked"
        assert thread.execution_outcome == "failed"
        assert thread.run_id is not None

        for model in (Approval, ToolCall):
            records = await db_session.scalars(
                select(model).where(
                    model.thread_id == thread_id
                )
            )

            assert records.all() == []

        reservation = await db_session.scalar(
            select(IdempotencyKey).where(
                IdempotencyKey.thread_id == thread_id,
                IdempotencyKey.operation == "invoke",
            )
        )

        assert reservation is not None
        assert reservation.status == "failed"
        assert reservation.run_id == thread.run_id

        for key in (
            headers["Idempotency-Key"],
            str(uuid4()),
        ):
            retry = await error_client.post(
                url,
                headers={
                    **headers,
                    "Idempotency-Key": key,
                },
                json=payload,
            )

            assert retry.status_code == 409, retry.text

    handler_lookup.assert_not_called()
    sdk.messages.create.assert_awaited_once()
    anthropic.assert_called_once()
    openai.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [True, False])
async def test_resume_conflict_does_not_leave_pending_reservation(
    client, db_session, owned_api_thread,
    provider_clients, decision
):
    from app.db.models import IdempotencyKey

    headers, thread_id = owned_api_thread
    anthropic, sdk, openai = provider_clients

    sdk.messages.create.return_value = native_response(
        SimpleNamespace(
            type="tool_use",
            id="toolu_resume_conflict_001",
            name="send_email",
            input=EMAIL_ARGS.copy(),
        )
    )

    invoked = await client.post(
        f"/threads/{thread_id}/invoke",
        headers=headers,
        json={"message": "Send a simulated email"},
    )

    assert invoked.status_code == 200, invoked.text

    result = invoked.json()

    assert result["status"] == "waiting_approval"
    assert len(result["approval_ids"]) == 1

    payload = {
        "run_id": result["run_id"],
        "approval_ids": result["approval_ids"],
        "decision": decision,
    }

    resume_headers = {
        **headers,
        "Idempotency-Key": str(uuid4()),
    }

    url = f"/threads/{thread_id}/resume"

    resumed = await client.post(
        url,
        headers=resume_headers,
        json=payload,
    )

    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "idle"

    duplicate_headers = {
        **headers,
        "Idempotency-Key": str(uuid4()),
    }

    duplicate = await client.post(
        url,
        headers=duplicate_headers,
        json={**payload, "decision": True},
    )

    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["code"] == "thread_not_waiting"

    await db_session.rollback()

    records = (
        await db_session.execute(
            select(
                IdempotencyKey.operation,
                IdempotencyKey.status,
            ).where(
                IdempotencyKey.thread_id == thread_id
            )
        )
    ).all()

    assert sorted(records) == [
        ("invoke", "completed"),
        ("resume", "completed"),
    ], f"Unexpected idempotency records: {records}"

    sdk.messages.create.assert_awaited_once()
    openai.assert_not_called()


@pytest.mark.asyncio
async def test_resume_reservation_survives_handler_failure(
    client, db_session, owned_api_thread,
    provider_clients, monkeypatch
):
    from httpx import ASGITransport, AsyncClient
    from app.main import app
    from app.db.models import IdempotencyKey

    headers, thread_id = owned_api_thread
    anthropic, sdk, openai = provider_clients

    sdk.messages.create.return_value = native_response(
        SimpleNamespace(
            type="tool_use",
            id="toolu_durability_001",
            name="send_email",
            input=EMAIL_ARGS.copy(),
        )
    )

    original_get_tool = execution.get_tool

    handler = AsyncMock(
        side_effect=RuntimeError("Simulated uncertain execution")
    )

    def get_test_tool(name):
        tool = original_get_tool(name)

        if name == "send_email":
            return replace(tool, handler=handler)

        return tool

    monkeypatch.setattr(execution, "get_tool", get_test_tool)

    invoked = await client.post(
        f"/threads/{thread_id}/invoke",
        headers=headers,
        json={"message": "Send a simulated email"},
    )

    assert invoked.status_code == 200, invoked.text

    result = invoked.json()

    assert result["status"] == "waiting_approval"
    assert len(result["approval_ids"]) == 1

    approval_id = UUID(result["approval_ids"][0])

    payload = {
        "run_id": result["run_id"],
        "approval_ids": result["approval_ids"],
        "decision": True,
    }

    resume_headers = {
        **headers,
        "Idempotency-Key": str(uuid4()),
    }

    url = f"/threads/{thread_id}/resume"

    async with AsyncClient(
        transport=ASGITransport(
            app=app,
            raise_app_exceptions=False,
        ),
        base_url="http://test",
    ) as failure_client:

        failed = await failure_client.post(
            url,
            headers=resume_headers,
            json=payload,
        )

        assert failed.status_code == 500, failed.text

        replay = await failure_client.post(
            url,
            headers=resume_headers,
            json=payload,
        )

        assert replay.status_code == 409, replay.text
        assert replay.json()["code"] == "idempotency_outcome_unknown"

        duplicate = await failure_client.post(
            url,
            headers={
                **headers,
                "Idempotency-Key": str(uuid4()),
            },
            json=payload,
        )

        assert duplicate.status_code == 409, duplicate.text
        assert duplicate.json()["code"] == "thread_not_waiting"

    await db_session.rollback()

    approval = await db_session.get(Approval, approval_id)
    call = await db_session.get(ToolCall, approval.tool_call_id)
    thread = await db_session.get(Thread, thread_id)

    assert approval.status == "approved"
    assert approval.decided_at is not None
    assert approval.execution_started_at is not None
    assert approval.executed_at is None
    assert call.result is None
    assert thread.status == "blocked"
    assert thread.execution_outcome == "outcome_unknown"

    records = (
        await db_session.execute(
            select(
                IdempotencyKey.operation,
                IdempotencyKey.status,
            ).where(
                IdempotencyKey.thread_id == thread_id
            )
        )
    ).all()

    assert sorted(records) == [
        ("invoke", "completed"),
        ("resume", "outcome_unknown"),
    ], f"Unexpected idempotency records: {records}"

    handler.assert_awaited_once_with(**EMAIL_ARGS)
    sdk.messages.create.assert_awaited_once()
    openai.assert_not_called()



@pytest.mark.asyncio
async def test_metering_accumulates_across_turns(
    client, db_session, owned_api_thread, provider_clients
):
    headers, thread_id = owned_api_thread
    anthropic, sdk, openai = provider_clients

    sdk.messages.create.return_value = native_response(
        SimpleNamespace(type="text", text="Acknowledged")
    )

    url = f"/threads/{thread_id}/invoke"

    for count in (1, 2):
        response = await client.post(
            url,
            headers={
                **headers,
                "Idempotency-Key": str(uuid4()),
            },
            json={"message": f"Conversation turn {count}"},
        )

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "idle"

        await assert_metered_usage(
            db_session, thread_id, "anthropic",
            expected_count=count,
        )

    assert sdk.messages.create.await_count == 2
    openai.assert_not_called()


@pytest.mark.asyncio
async def test_provider_failure_creates_no_usage(
    db_session
):
    from app.llm.metering import metered_chat
    from app.llm.models import LLMRequest, Message, LLMError

    gateway = AsyncMock()
    gateway.chat.side_effect = LLMError("Simulated provider failure")

    user_id = uuid4()

    request = LLMRequest(
        messages=[Message(role="user", content="Hello")],
        model="mock-model",
    )

    with pytest.raises(LLMError):
        await metered_chat(
            gateway=gateway,
            request=request,
            session=db_session,
            user_id=user_id,
            provider="anthropic",
        )

    records = (
        await db_session.scalars(
            select(UsageLog).where(UsageLog.user_id == user_id)
        )
    ).all()

    assert records == []
    gateway.chat.assert_awaited_once()
