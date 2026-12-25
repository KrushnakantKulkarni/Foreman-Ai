"""Financial admission at mocked provider boundaries."""
from types import SimpleNamespace
import asyncio
import json
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core import budget
from app.db.models import BudgetReservation, User


def raw_resource(resource, provider):
    """Expose each SDK's raw/parsed views of the same mocked response."""
    async def create(**kwargs):
        parsed = await resource.create(**kwargs)
        usage = parsed.usage
        names = (("input_tokens", "output_tokens") if provider == "anthropic"
                 else ("prompt_tokens", "completion_tokens", "total_tokens"))
        evidence = {"model": parsed.model, "usage": {
            name: getattr(usage, name, None) for name in names
        }}
        parse = AsyncMock if provider == "anthropic" else Mock
        return SimpleNamespace(http_response=Mock(json=lambda: evidence), parse=parse(return_value=parsed))

    resource.with_raw_response = SimpleNamespace(create=create)
    return resource


@pytest.fixture
async def funded_chat(db_session):
    owner = User(email=f"{uuid4()}@example.test", password_hash="unused", is_owner=True)
    db_session.add(owner)
    await db_session.commit()
    with budget.paid_stage(owner.id, uuid4(), "chat"):
        yield owner.id


async def test_pre_dispatch_admission_and_replay(db_session, funded_chat):
    from app.db.session import AsyncSessionLocal

    async def respond(**kwargs):
        async with AsyncSessionLocal() as independent:
            row = (await independent.scalars(select(BudgetReservation))).one()
            assert row.status == "reserved" and row.user_id == funded_chat
        return SimpleNamespace(model="gpt-4", usage=SimpleNamespace(
            prompt_tokens=1, completion_tokens=1, total_tokens=2))

    sdk = raw_resource(SimpleNamespace(create=AsyncMock(side_effect=respond)), "openai")
    params = {"model": "gpt-4", "messages": [], "max_tokens": 1000}
    await budget.dispatch_chat(sdk, "openai", params)
    with pytest.raises(budget.BudgetError, match="budget_reservation_uncertain"):
        await budget.dispatch_chat(sdk, "openai", params)
    sdk.create.assert_awaited_once()
    assert (await db_session.scalars(select(BudgetReservation))).one().settled_microusd == 90


async def test_missing_context_no_dispatch():
    from app.llm.embeddings import embed_texts
    sdk = Mock()
    with pytest.raises(budget.BudgetError, match="budget_unavailable"):
        await budget.dispatch_chat(sdk, "openai", {})
    assert not sdk.mock_calls
    with pytest.raises(budget.BudgetError, match="budget_unavailable"):
        await embed_texts(["test"], api_key="test-only")


@pytest.mark.parametrize("fail_write", [True, False])
async def test_historical_write_cannot_reopen_capacity(db_session, funded_chat, monkeypatch, fail_write):
    from app.llm import metering
    from app.llm.openai_adapter import OpenAIAdapter
    from app.llm.models import LLMRequest, Message

    sdk = raw_resource(SimpleNamespace(create=AsyncMock(return_value=SimpleNamespace(
        model="gpt-4", usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
    ))), "openai")
    adapter = OpenAIAdapter(api_key="test-only")
    monkeypatch.setattr(adapter._client.chat, "completions", sdk)
    entered, release = asyncio.Event(), asyncio.Event()
    async def commit():
        entered.set()
        await release.wait()
        if fail_write:
            raise ConnectionError()
    historical = SimpleNamespace(add=Mock(), commit=commit, close=AsyncMock())
    monkeypatch.setattr(metering, "AsyncSessionLocal", lambda: historical)
    request = LLMRequest(model="gpt-4", messages=[Message(role="user", content="test")])
    task = asyncio.create_task(metering.metered_chat(adapter, request, None, funded_chat, "openai"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        row = (await db_session.scalars(select(BudgetReservation))).one()
        assert row.settled_microusd == 90
        monkeypatch.setattr(budget.settings, "owner_daily_budget_microusd", row.reserved_microusd + 89)
        with budget.paid_stage(funded_chat, uuid4(), "chat"):
            with pytest.raises(budget.BudgetError, match="user_budget_exceeded"):
                await adapter.chat(request)
    finally:
        release.set()
        await task
        await adapter._client.close()
    sdk.create.assert_awaited_once()
    with budget.paid_stage(funded_chat, uuid4(), "chat"):
        with pytest.raises(budget.BudgetError, match="user_budget_exceeded"):
            await adapter.chat(request)
    sdk.create.assert_awaited_once()


@pytest.mark.parametrize("provider,evidence", [
    ("openai", {}),
    ("openai", {"usage": None}),
    ("openai", {"usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}),
    ("openai", {"usage": {"prompt_tokens": 0, "completion_tokens": 2, "total_tokens": 2}}),
    ("openai", {"usage": {"prompt_tokens": True, "completion_tokens": 0, "total_tokens": 1}}),
    ("openai", {"usage": {"prompt_tokens": 1, "completion_tokens": 0, "total_tokens": 0}}),
    ("openai", {"model": "other", "usage": {"prompt_tokens": 1, "completion_tokens": 0, "total_tokens": 1}}),
    ("openai", {"usage": {"prompt_tokens": 1, "completion_tokens": 0, "total_tokens": 1, "new_billing_units": 1}}),
    ("openai", {"usage": {"prompt_tokens": 1, "completion_tokens": 0, "total_tokens": 1,
                          "prompt_tokens_details": {"cached_tokens": 0}}}),
    ("anthropic", {}),
    ("anthropic", {"usage": {"input_tokens": 0, "output_tokens": 0}}),
    ("anthropic", {"usage": {"input_tokens": 0, "output_tokens": 2}}),
    ("anthropic", {"usage": {"input_tokens": True, "output_tokens": 1}}),
    ("anthropic", {"usage": {"input_tokens": 1, "output_tokens": 0, "cache_read_input_tokens": 1}}),
    ("anthropic", {"usage": {"input_tokens": 1, "output_tokens": 0, "service_tier": "batch"}}),
    ("anthropic", {"model": "claude-3-haiku-20240307", "usage": {"input_tokens": 1, "output_tokens": 0}}),
])
async def test_unreliable_raw_evidence_retains_exposure(db_session, funded_chat, provider, evidence):
    model = "claude-3-haiku" if provider == "anthropic" else "gpt-4"
    parse = AsyncMock() if provider == "anthropic" else Mock()
    raw = SimpleNamespace(http_response=Mock(json=lambda: {"model": model, **evidence}), parse=parse)
    sdk = SimpleNamespace(with_raw_response=SimpleNamespace(create=AsyncMock(return_value=raw)))
    await budget.dispatch_chat(sdk, provider, {"model": model, "max_tokens": 1000})
    row = (await db_session.scalars(select(BudgetReservation))).one()
    assert row.status == "uncertain" and row.settled_microusd is None and row.reserved_microusd > 0
    with budget.paid_stage(funded_chat, row.operation_id, "query"):
        with pytest.raises(budget.BudgetError, match="budget_reservation_uncertain"):
            await budget.reserve(budget.current_operation("query"), "openai", "text-embedding-3-small", 10, 0)


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
async def test_positive_input_zero_output_settles(db_session, funded_chat, provider):
    model = "claude-3-haiku" if provider == "anthropic" else "gpt-4"
    usage = ({"input_tokens": 10, "output_tokens": 0} if provider == "anthropic"
             else {"prompt_tokens": 10, "completion_tokens": 0, "total_tokens": 10})
    parse = AsyncMock() if provider == "anthropic" else Mock()
    raw = SimpleNamespace(http_response=Mock(json=lambda: {"model": model, "usage": usage}), parse=parse)
    sdk = SimpleNamespace(with_raw_response=SimpleNamespace(create=AsyncMock(return_value=raw)))
    await budget.dispatch_chat(sdk, provider, {"model": model, "max_tokens": 1000})
    row = (await db_session.scalars(select(BudgetReservation))).one()
    assert row.status == "settled" and row.settled_microusd == budget.microusd(row.pricing_snapshot, 10, 0)


@pytest.mark.parametrize("counts,expected_status,expected_usage", [
    ({"prompt_tokens": 0, "total_tokens": 0}, "uncertain", [(0, 0)]),
    ({"prompt_tokens": 0}, "uncertain", [(0, None)]),
    ({}, "uncertain", []),
    (None, "uncertain", []),
    ({"prompt_tokens": True, "total_tokens": True}, "uncertain", []),
    ({"prompt_tokens": 5, "total_tokens": 6}, "uncertain", [(5, 6)]),
    ({"prompt_tokens": 5, "total_tokens": 5, "extra": 1}, "uncertain", [(5, 5)]),
    ({"prompt_tokens": 5, "total_tokens": 5}, "settled", [(5, 5)]),
    ({"prompt_tokens": 5}, "settled", [(5, None)]),
])
async def test_embedding_usage_evidence_settlement(monkeypatch, db_session, counts, expected_status, expected_usage):
    from app.llm import embeddings
    from tests.unit.test_embeddings import item, reply

    owner = User(email=f"{uuid4()}@example.test", password_hash="unused", is_owner=True)
    db_session.add(owner)
    await db_session.commit()
    raw = reply([item(0)]) if counts is None else reply([item(0)], counts)
    client = SimpleNamespace(
        embeddings=SimpleNamespace(with_raw_response=SimpleNamespace(create=AsyncMock(return_value=raw))),
        close=AsyncMock(),
    )
    monkeypatch.setattr(embeddings, "AsyncOpenAI", lambda **_: client)
    collected = []
    with budget.paid_stage(owner.id, uuid4(), "query"):
        await embeddings.embed_texts(["query"], api_key="test-only", usage=collected)
    row = (await db_session.scalars(select(BudgetReservation))).one()
    assert row.status == expected_status
    if expected_status == "uncertain":
        assert row.settled_microusd is None and row.reserved_microusd > 0
    else:
        assert row.settled_microusd == budget.microusd(row.pricing_snapshot, 5, 0)
    assert [(u.prompt_tokens, u.total_tokens) for u in collected] == expected_usage


async def test_embedding_preserves_budget_cleanup_unconfirmed_when_close_fails(monkeypatch, db_session):
    from app.llm import embeddings
    from tests.unit.test_embeddings import item, reply

    owner = User(email=f"{uuid4()}@example.test", password_hash="unused", is_owner=True)
    db_session.add(owner)
    await db_session.commit()
    raw = reply([item(0)], {"prompt_tokens": 5})
    client = SimpleNamespace(
        embeddings=SimpleNamespace(with_raw_response=SimpleNamespace(create=AsyncMock(return_value=raw))),
        close=AsyncMock(side_effect=RuntimeError("close-failed")),
    )
    monkeypatch.setattr(embeddings, "AsyncOpenAI", lambda **_: client)
    monkeypatch.setattr(embeddings, "settle", AsyncMock(side_effect=budget.BudgetCleanupUnconfirmed()))
    with budget.paid_stage(owner.id, uuid4(), "query"):
        with pytest.raises(budget.BudgetCleanupUnconfirmed):
            await embeddings.embed_texts(["query"], api_key="test-only")


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
async def test_native_sdk_raw_receipt(monkeypatch, funded_chat, db_session, provider):
    import httpx
    import httpx2
    from app.llm import anthropic_adapter, openai_adapter
    from app.llm.models import LLMRequest, Message

    if provider == "anthropic":
        module, sdk_name, http, model = anthropic_adapter, "AsyncAnthropic", httpx2, "claude-3-haiku"
        payload = {"id": "message", "type": "message", "role": "assistant", "model": model,
                   "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                   "usage": {"input_tokens": 9, "output_tokens": 3}}
        adapter_type = module.AnthropicAdapter
    else:
        module, sdk_name, http, model = openai_adapter, "AsyncOpenAI", httpx, "gpt-3.5-turbo"
        payload = {"id": "message", "object": "chat.completion", "created": 1, "model": model,
                   "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                                "finish_reason": "stop"}],
                   "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12}}
        adapter_type = module.OpenAIAdapter

    native = getattr(module, sdk_name)
    sent = []
    def transport(request):
        sent.append(request.content)
        return http.Response(200, json=payload)
    async with http.AsyncClient(transport=http.MockTransport(transport)) as client:
        monkeypatch.setattr(module, sdk_name, lambda **kwargs: native(http_client=client, **kwargs))
        options = ({"allowed_tools": frozenset({"send_email", "search_knowledge_base"})}
                   if provider == "anthropic" else {})
        adapter = adapter_type(api_key="test-only", **options)
        assert adapter._client.max_retries == 0
        request = LLMRequest(model=model, max_tokens=2000, messages=[
            Message(role="system", content="System policy \u2603"),
            Message(role="user", content="Prior question caf\u00e9"),
            Message(role="assistant", content="Prior reply \U0001f527"),
            Message(role="user", content="Hello\u2603"),
        ])
        result = await adapter.chat(request)
        assert result.content == "ok" and result.usage.total_tokens == 12
        initial_body = json.loads(sent[0])
        assert initial_body["max_tokens"] == 1000
        if provider == "anthropic":
            assert initial_body["system"] == "System policy \u2603"
            assert {t["name"] for t in initial_body["tools"]} == {"send_email", "search_knowledge_base"}
        else:
            assert [m["role"] for m in initial_body["messages"]] == ["system", "user", "assistant", "user"]
        request.messages[-1].content += "a" * (65536 - len(sent[0]))
        with budget.paid_stage(funded_chat, uuid4(), "chat"):
            await adapter.chat(request)
        request.messages[-1].content += "x"
        with budget.paid_stage(funded_chat, uuid4(), "chat"):
            with pytest.raises(budget.BudgetError, match="provider_request_too_large") as denied:
                await adapter.chat(request)
        assert denied.value.status_code == 422
    assert len(sent) == 2 and len(sent[1]) == 65536
    rows = (await db_session.scalars(select(BudgetReservation).order_by(BudgetReservation.created_at))).all()
    assert len(rows) == 2
    for row, body in zip(rows, sent):
        assert row.status == "settled" and row.settled_microusd == budget.microusd(row.pricing_snapshot, 9, 3)
        assert row.reserved_microusd == budget.microusd(row.pricing_snapshot, len(body) + 256, 1000, estimate=True)
