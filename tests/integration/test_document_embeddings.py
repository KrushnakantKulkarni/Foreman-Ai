import asyncio
from threading import BoundedSemaphore
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import event, select, text, update

from app.api.routes import documents
from app.core import rate_limiter
from app.core.redis_client import RedisUnavailable, redis_command
from app.db.models import Document, DocumentUpload, UsageLog
from app.db.models import BudgetReservation, FeatureFlag
from app.db.session import AsyncSessionLocal, engine
from app.llm import embeddings
from tests.integration.test_documents import headers, make_user
from tests.unit.test_embeddings import item, reply


@pytest.fixture
def sdk(monkeypatch):
    async def succeed(*, input, **kwargs):
        assert engine.pool.checkedout() == 0
        return reply([item(i) for i in range(len(input))], {"prompt_tokens": 1000})

    provider = SimpleNamespace(embeddings=SimpleNamespace(create=AsyncMock(side_effect=succeed)), close=AsyncMock())
    provider.embeddings.with_raw_response = provider.embeddings
    factory = Mock(return_value=provider)
    monkeypatch.setattr(documents.settings, "openai_api_key", "test")
    monkeypatch.setattr(embeddings, "AsyncOpenAI", factory)
    monkeypatch.setattr(documents, "embedding_slots", BoundedSemaphore(2))
    return provider, factory


async def upload(session, owner, count=1):
    result = await documents.repository.create_upload_with_chunks(
        session, user_id=owner, filename="test.txt", content_type="text/plain", size_bytes=count,
        chunks=[{"chunk_index": i, "content": f"chunk {i}"} for i in range(count)],
    )
    await session.commit()
    return result.id


def embed(client, user, doc):
    return client.post(f"/documents/{doc}/embed", headers=headers(user))


async def state(id):
    async with AsyncSessionLocal() as session:
        result = await session.get(DocumentUpload, id)
        vectors = (await session.scalars(select(Document.embedding).where(Document.upload_id == id)
                                         .order_by(Document.chunk_index))).all()
        return result, vectors


async def usage_tokens(session, user_id):
    rows = (await session.scalars(select(UsageLog).where(UsageLog.user_id == user_id))).all()
    assert all(row.agent_id is None and row.provider == "openai"
               and row.model == embeddings.MODEL and row.output_tokens == 0 for row in rows)
    return sorted(row.input_tokens for row in rows)


async def test_unconfirmed_accounting_retains_embedding_capacity(client, db_session, sdk, monkeypatch):
    from app.documents.ingestion import resource_admission_blocked
    from app.llm import metering

    user = await make_user(db_session)
    target, other = await upload(db_session, user), await upload(db_session, user)

    def metering_session():
        session = AsyncSessionLocal()
        close = session.close

        async def missing_confirmation():
            await close()
            raise OSError("private metering detail")

        session.close = missing_confirmation
        return session

    monkeypatch.setattr(metering, "AsyncSessionLocal", metering_session)
    response = await embed(client, user, target)
    assert (response.status_code, response.json()["code"]) == (503, "resource_cleanup_unconfirmed")
    assert "private metering detail" not in response.text
    assert resource_admission_blocked.is_set() and documents.embedding_slots._value == 1
    assert (await state(target))[0].status == "ready"
    assert (await embed(client, user, other)).json()["code"] == "resource_cleanup_unconfirmed"
    assert (await state(other))[0].status == "parsed"
    assert await usage_tokens(db_session, user) == [1000]
    sdk[0].embeddings.create.assert_awaited_once()


@pytest.mark.parametrize("lost", ["settlement_ack", "cleanup"])
async def test_unconfirmed_settlement_stops_document(client, db_session, sdk, monkeypatch, lost):
    from sqlalchemy.ext.asyncio import AsyncSession

    owner = await make_user(db_session)
    doc = await upload(db_session, owner, 65)
    before_slots = documents.embedding_slots._value
    settle = embeddings.settle
    async def interrupt(*args):
        method = "commit" if lost == "settlement_ack" else "close"
        original = getattr(AsyncSession, method)
        async def lose_ack(session):
            await original(session)
            raise ConnectionError("private-test-detail")
        with monkeypatch.context() as patch:
            patch.setattr(AsyncSession, method, lose_ack)
            return await settle(*args)
    monkeypatch.setattr(embeddings, "settle", interrupt)
    try:
        response = await embed(client, owner, doc)
        assert (response.status_code, response.json()["code"]) == (503, "budget_reservation_uncertain")
        assert "private-test-detail" not in response.text
        record, vectors = await state(doc)
        assert record.status == "processing" and all(v is None for v in vectors)
        assert (await embed(client, owner, doc)).status_code == 409
        sdk[0].embeddings.create.assert_awaited_once()
        row = (await db_session.scalars(select(BudgetReservation))).one()
        assert row.operation_id == record.embedding_run_id and row.operation_index == 0
        assert row.settled_microusd == 20
        expected_slots = before_slots - 1 if lost == "cleanup" else before_slots
        assert documents.embedding_slots._value == expected_slots
    finally:
        if documents.embedding_slots._value < before_slots:
            documents.embedding_slots.release()


async def test_embedding_lifecycle_retry_and_uncertain_usage(client, db_session, sdk):
    import httpx
    from openai import APITimeoutError

    owner = await make_user(db_session)
    doc = await upload(db_session, owner, 65)
    create = sdk[0].embeddings.create
    original = create.side_effect

    # 1. Confirmed local provider termination with uncertain billing allows explicit retry with new run_id.
    create.side_effect = APITimeoutError(request=httpx.Request("POST", "https://api.openai.com/v1/embeddings"))
    response = await embed(client, owner, doc)
    assert (response.status_code, response.json()["code"]) == (504, "embedding_timeout")
    first_upload, vectors = await state(doc)
    first_run = first_upload.embedding_run_id
    assert first_upload.status == "failed" and all(v is None for v in vectors)
    rows = (await db_session.scalars(select(BudgetReservation))).all()
    assert [(r.operation_id, r.operation_index, r.status) for r in rows] == [(first_run, 0, "reserved")]

    # 2. Retry gets a new operation identity & reservation; batch 0 zero usage stops batch 1 and retains exposure.
    async def zero_usage(**kwargs):
        from tests.unit.test_embeddings import item, reply
        return reply([item(i) for i in range(len(kwargs["input"]))], {"prompt_tokens": 0, "total_tokens": 0})
    create.side_effect = zero_usage
    response = await embed(client, owner, doc)
    assert (response.status_code, response.json()["code"]) == (503, "budget_reservation_uncertain")
    second_upload, vectors = await state(doc)
    second_run = second_upload.embedding_run_id
    assert second_run != first_run and second_upload.status == "processing" and all(v is None for v in vectors)
    assert (await embed(client, owner, doc)).status_code == 409
    rows = (await db_session.scalars(select(BudgetReservation).order_by(BudgetReservation.created_at))).all()
    assert [(r.operation_id, r.operation_index, r.status) for r in rows] == [
        (first_run, 0, "reserved"), (second_run, 0, "uncertain"),
    ]
    assert all(r.settled_microusd is None and r.reserved_microusd > 0 for r in rows)
    create.side_effect = original


async def test_switch_before_first_batch_and_user_budget_denial(client, db_session, sdk, monkeypatch):
    from app.core.config import settings

    owner = await make_user(db_session)
    doc = await upload(db_session, owner, 1)
    before_slots = documents.embedding_slots._value

    # 1. User budget denied before batch 0: zero provider calls, upload failed, slot released.
    monkeypatch.setattr(settings, "owner_daily_budget_microusd", 1)
    response = await embed(client, owner, doc)
    assert (response.status_code, response.json()["code"]) == (429, "user_budget_exceeded")
    upload_row, vectors = await state(doc)
    assert upload_row.status == "failed" and vectors == [None]
    sdk[0].embeddings.create.assert_not_awaited()
    assert (await db_session.scalars(select(BudgetReservation))).all() == []
    assert documents.embedding_slots._value == before_slots

    # 2. Kill switch disabled before batch 0: zero provider calls, upload failed, slot released.
    monkeypatch.setattr(settings, "owner_daily_budget_microusd", 1_000_000)
    await db_session.execute(update(FeatureFlag).where(FeatureFlag.name == "INVOKES_ENABLED").values(enabled=False))
    await db_session.commit()
    response = await embed(client, owner, doc)
    assert (response.status_code, response.json()["code"]) == (503, "invokes_disabled")
    upload_row, vectors = await state(doc)
    assert upload_row.status == "failed" and vectors == [None]
    sdk[0].embeddings.create.assert_not_awaited()
    assert (await db_session.scalars(select(BudgetReservation))).all() == []
    assert documents.embedding_slots._value == before_slots


async def test_switch_between_batches(client, db_session, sdk):
    owner = await make_user(db_session)
    doc = await upload(db_session, owner, 65)
    create = sdk[0].embeddings.create
    respond = create.side_effect
    async def disable_after_dispatch(**kwargs):
        async with AsyncSessionLocal.begin() as session:
            await session.execute(update(FeatureFlag).where(FeatureFlag.name == "INVOKES_ENABLED").values(enabled=False))
        return await respond(**kwargs)
    create.side_effect = disable_after_dispatch
    response = await embed(client, owner, doc)
    assert (response.status_code, response.json()["code"]) == (503, "invokes_disabled")
    upload_row, vectors = await state(doc)
    assert vectors == [None] * 65 and upload_row.status == "failed"
    create.assert_awaited_once()
    row = (await db_session.scalars(select(BudgetReservation))).one()
    assert (row.operation_id, row.operation_index, row.settled_microusd) == (upload_row.embedding_run_id, 0, 20)
    assert await usage_tokens(db_session, owner) == [1000]


async def test_http_access_and_ready_replay(client, db_session, sdk):
    provider, factory = sdk
    owner = await make_user(db_session)
    foreign = await make_user(db_session)
    expired = await make_user(db_session, "expired")
    doc = await upload(db_session, owner)
    expired_doc = await upload(db_session, expired)
    assert (await client.post(f"/documents/{doc}/embed")).status_code == 401
    for id in (doc, uuid4()):
        denied = await embed(client, foreign, id)
        assert (denied.status_code, denied.json()["code"]) == (404, "document_not_found")
    denied = await embed(client, expired, expired_doc)
    assert (denied.status_code, denied.json()["code"]) == (403, "demo_expired")
    factory.assert_not_called()
    assert await usage_tokens(db_session, owner) == []
    ready = await embed(client, owner, doc)
    assert ready.status_code == 200 and ready.json()["status"] == "ready"
    assert (await embed(client, owner, doc)).json() == ready.json()
    row, vectors = await state(doc)
    assert row.embedding_run_id is not None and row.embedding_model == embeddings.MODEL
    assert len(vectors[0]) == 1536 and vectors[0][0] == 1
    provider.embeddings.create.assert_awaited_once()
    assert await usage_tokens(db_session, owner) == [1000]
    ledger = (await db_session.scalars(select(BudgetReservation))).one()
    assert (ledger.operation_id, ledger.operation_index, ledger.status, ledger.settled_microusd) == (
        row.embedding_run_id, 0, "settled", 20,
    )


@pytest.mark.parametrize("failure,status,code", [
    ("config", 503, "embedding_provider_unavailable"), ("redis", 503, "limiter_unavailable"),
    ("timeout", 504, "embedding_timeout"), ("later_batch", 503, "embedding_provider_unavailable"),
])
async def test_failure_and_explicit_retry(client, db_session, sdk, monkeypatch, failure, status, code):
    provider, factory = sdk
    owner = await make_user(db_session)
    doc = await upload(db_session, owner, 65)
    success = provider.embeddings.create.side_effect

    async def fail(*, input, **kwargs):
        if failure == "timeout":
            raise TimeoutError("private failure")
        if len(input) == 1:
            return reply([])
        return await success(input=input, **kwargs)

    with monkeypatch.context() as patch:
        if failure == "config":
            patch.setattr(documents.settings, "openai_api_key", "")
        elif failure == "redis":
            patch.setattr(rate_limiter, "redis_command", AsyncMock(side_effect=RedisUnavailable("private failure")))
        else:
            provider.embeddings.create.side_effect = fail
        response = await embed(client, owner, doc)
    assert (response.status_code, response.json()["code"]) == (status, code)
    assert "private failure" not in response.text
    row, vectors = await state(doc)
    assert all(v is None for v in vectors)
    assert await usage_tokens(db_session, owner) == ([1000] if failure == "later_batch" else [])
    if failure in {"config", "redis"}:
        factory.assert_not_called()
        assert row.status == "parsed" and row.embedding_run_id is None
    else:
        assert row.status == "failed" and row.embedding_run_id is not None
        assert provider.embeddings.create.await_count == (1 if failure == "timeout" else 2)
        provider.embeddings.create.side_effect = success
        assert (await embed(client, owner, doc)).status_code == 200
        assert (await state(doc))[0].embedding_run_id != row.embedding_run_id
        expected = [1000, 2000] if failure == "later_batch" else [2000]
        assert await usage_tokens(db_session, owner) == expected


async def test_invalid_vectors_preserve_provider_usage(client, db_session, sdk):
    owner = await make_user(db_session)
    doc = await upload(db_session, owner)
    sdk[0].embeddings.create.side_effect = None
    sdk[0].embeddings.create.return_value = reply([], {"total_tokens": 17})
    response = await embed(client, owner, doc)
    assert (response.status_code, response.json()["code"]) == (503, "embedding_provider_unavailable")
    row, vectors = await state(doc)
    assert row.status == "failed" and vectors == [None]
    assert await usage_tokens(db_session, owner) == [17]


async def test_real_redis_rate_limit_and_ready_replay(client, db_session, sdk, monkeypatch):
    owner = await make_user(db_session)
    docs = [await upload(db_session, owner) for _ in range(3)]
    monkeypatch.setattr(rate_limiter, "redis_command", redis_command)
    key = rate_limiter.limiter_key("document-embed", str(owner))
    try:
        assert (await embed(client, owner, docs[0])).status_code == 200
        assert (await embed(client, owner, docs[0])).status_code == 200
        assert (await embed(client, owner, docs[1])).status_code == 200
        third = await embed(client, owner, docs[2])
        assert (third.status_code, third.json()["code"]) == (429, "rate_limit_exceeded")
        assert (await state(docs[2]))[0].status == "parsed"
        assert sdk[0].embeddings.create.await_count == 2
    finally:
        # The fixed-window key expires even when a check fails.
        await redis_command("EVAL", "return redis.call('DEL', KEYS[1])", 1, key)


async def test_claim_user_and_process_capacity_and_delete_conflict(client, db_session, sdk):
    provider, _ = sdk
    owners = [await make_user(db_session) for _ in range(3)]
    docs = [await upload(db_session, user) for user in owners]
    sibling = await upload(db_session, owners[0])
    entered, release = asyncio.Event(), asyncio.Event()
    called = 0

    async def held(*, input, **kwargs):
        nonlocal called
        called += 1
        if called == 2:
            entered.set()
        await release.wait()
        return reply([item(0)], {"prompt_tokens": 1000})

    provider.embeddings.create.side_effect = held
    tasks = [asyncio.create_task(embed(client, user, doc)) for user, doc in zip(owners[:2], docs[:2])]
    try:
        async with asyncio.timeout(8):
            await entered.wait()
            assert engine.pool.checkedout() == 0
            runs = [(await state(doc))[0] for doc in docs[:2]]
            assert all(row.status == "processing" and row.embedding_run_id for row in runs)
            assert runs[0].embedding_run_id != runs[1].embedding_run_id
            for doc in (docs[0], sibling):
                assert (await embed(client, owners[0], doc)).status_code == 409
            assert (await client.delete(f"/documents/{docs[0]}", headers=headers(owners[0]))).status_code == 409
            response = await embed(client, owners[2], docs[2])
            assert (response.status_code, response.json()["code"]) == (429, "embedding_capacity_exceeded")
    finally:
        release.set()
        results = await asyncio.gather(*tasks)
    assert [r.status_code for r in results] == [200, 200]
    assert (await embed(client, owners[2], docs[2])).status_code == 200


async def test_delete_wins_admission_under_user_lock(client, db_session, sdk, monkeypatch):
    owner = await make_user(db_session)
    doc = await upload(db_session, owner)
    remove = documents.repository.delete_upload
    deleted, admission, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    lock = documents.repository.lock_user

    async def delete_first(*args, **kwargs):
        result = await remove(*args, **kwargs)
        deleted.set()
        await release.wait()
        return result

    async def observe(*args, **kwargs):
        if deleted.is_set():
            admission.set()
        await lock(*args, **kwargs)

    monkeypatch.setattr(documents.repository, "delete_upload", delete_first)
    monkeypatch.setattr(documents.repository, "lock_user", observe)
    deleting = asyncio.create_task(client.delete(f"/documents/{doc}", headers=headers(owner)))
    embedding = None
    try:
        await asyncio.wait_for(deleted.wait(), 5)
        embedding = asyncio.create_task(embed(client, owner, doc))
        await asyncio.wait_for(admission.wait(), 5)
        assert not embedding.done()
    finally:
        release.set()
        await asyncio.gather(*(t for t in (deleting, embedding) if t is not None))
    assert (deleting.result().status_code, embedding.result().status_code) == (204, 404)
    sdk[1].assert_not_called()
    assert await state(doc) == (None, [])


@pytest.mark.parametrize("change", ["write_failure", "attempt", "content"])
async def test_finalization_rejects_stale_or_rolls_back(client, db_session, sdk, monkeypatch, change):
    owner = await make_user(db_session)
    doc = await upload(db_session, owner)
    provider, _ = sdk
    replacement = uuid4()
    store = documents.repository.store_embeddings

    async def fail_after_write(*args, **kwargs):
        await store(*args, **kwargs)
        raise RuntimeError("private storage error")

    async def mutate(**kwargs):
        async with AsyncSessionLocal.begin() as session:
            if change == "attempt":
                await session.execute(update(DocumentUpload).where(DocumentUpload.id == doc)
                                      .values(embedding_run_id=replacement))
            if change == "content":
                await session.execute(update(Document).where(Document.upload_id == doc).values(content="modified"))
        return reply([item(0)], {"prompt_tokens": 1000})

    if change == "write_failure":
        monkeypatch.setattr(documents.repository, "store_embeddings", fail_after_write)
    else:
        provider.embeddings.create.side_effect = mutate
    response = await embed(client, owner, doc)
    assert response.status_code == (503 if change == "write_failure" else 409)
    row, vectors = await state(doc)
    assert vectors == [None]
    assert await usage_tokens(db_session, owner) == [1000]
    if change == "attempt":
        assert row.embedding_run_id == replacement and row.status == "processing"
    else:
        assert row.status == "failed"


async def test_uncertain_final_commit_does_not_overwrite_ready(client, db_session, sdk, monkeypatch):
    owner = await make_user(db_session)
    doc = await upload(db_session, owner)
    store = documents.repository.store_embeddings

    def after_commit(session):
        raise OSError("synthetic lost commit acknowledgement")

    async def lose_ack(session, *args, **kwargs):
        await store(session, *args, **kwargs)
        event.listen(session.sync_session, "after_commit", after_commit, once=True)

    monkeypatch.setattr(documents.repository, "store_embeddings", lose_ack)
    response = await embed(client, owner, doc)
    assert (response.status_code, response.json()["code"]) == (503, "embedding_state_unavailable")
    assert engine.pool.checkedout() == 0
    row, vectors = await state(doc)
    assert row.status == "ready" and vectors[0][0] == 1
    assert (await embed(client, owner, doc)).status_code == 200
    sdk[0].embeddings.create.assert_awaited_once()
    assert await usage_tokens(db_session, owner) == [1000]


@pytest.mark.parametrize("phase", ["admission", "finalization"])
async def test_lifecycle_deadline_bounds_postgresql_row_lock(client, db_session, sdk, monkeypatch, phase):
    owner = await make_user(db_session)
    doc = await upload(db_session, owner)
    provider, factory = sdk
    provider_entered, release_provider = asyncio.Event(), asyncio.Event()
    locking, cleanup, release_cleanup = asyncio.Event(), asyncio.Event(), asyncio.Event()
    observed = []
    lock_user = documents.repository.lock_user
    fail_embedding = documents._fail_embedding
    target_call = 1 if phase == "admission" else 2
    monkeypatch.setattr(documents, "OPERATION_TIMEOUT", 1.5)

    async def hold_provider(**kwargs):
        provider_entered.set()
        await release_provider.wait()
        return reply([item(0)])

    async def watch_lock(session, *, user_id):
        observed.append(await session.scalar(text("SELECT pg_backend_pid()")))
        if len(observed) == target_call:
            locking.set()
        return await lock_user(session, user_id=user_id)

    async def watch_cleanup(*args):
        cleanup.set()
        await asyncio.wait_for(release_cleanup.wait(), 5)
        await fail_embedding(*args)

    provider.embeddings.create.side_effect = hold_provider
    monkeypatch.setattr(documents.repository, "lock_user", watch_lock)
    monkeypatch.setattr(documents, "_fail_embedding", watch_cleanup)
    task = None
    try:
        async with asyncio.timeout(6):
            if phase == "finalization":
                task = asyncio.create_task(embed(client, owner, doc))
                await provider_entered.wait()
            async with AsyncSessionLocal() as blocker, blocker.begin():
                pid = await blocker.scalar(text("SELECT pg_backend_pid()"))
                await lock_user(blocker, user_id=owner)
                if phase == "admission":
                    task = asyncio.create_task(embed(client, owner, doc))
                else:
                    release_provider.set()
                await locking.wait()
                waiter = observed[target_call - 1]
                assert waiter != pid
                while pid not in await blocker.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": waiter}):
                    await asyncio.sleep(0.01)
                if phase == "admission":
                    response = await task
                    factory.assert_not_called()
                else:
                    await cleanup.wait()
                    row, vectors = await state(doc)
                    assert row.status == "processing" and vectors == [None]
            release_cleanup.set()
            response = await task
    finally:
        release_provider.set()
        release_cleanup.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    assert (response.status_code, response.json()["code"]) == (504, "embedding_timeout")
    row, vectors = await state(doc)
    assert vectors == [None]
    assert row.status == ("parsed" if phase == "admission" else "failed")
    assert (row.embedding_run_id is None) == (phase == "admission")


async def test_redis_admission_timeout_never_calls_provider(client, db_session, sdk, monkeypatch):
    owner = await make_user(db_session)
    doc = await upload(db_session, owner)
    entered, interrupted = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(documents, "OPERATION_TIMEOUT", 0.75)

    async def blocked_redis(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            interrupted.set()

    monkeypatch.setattr(rate_limiter, "redis_command", blocked_redis)
    task = asyncio.create_task(embed(client, owner, doc))
    await asyncio.wait_for(entered.wait(), 3)
    response = await asyncio.wait_for(task, 4)
    assert (response.status_code, response.json()["code"]) == (504, "embedding_timeout")
    assert interrupted.is_set()
    sdk[1].assert_not_called()
    row, vectors = await state(doc)
    assert row.status == "parsed" and row.embedding_run_id is None and vectors == [None]


async def test_one_deadline_through_batches_and_uncommitted_vector_write(client, db_session, sdk, monkeypatch):
    owner = await make_user(db_session)
    doc = await upload(db_session, owner, 65)
    admission, release, written = asyncio.Event(), asyncio.Event(), asyncio.Event()
    clock = asyncio.get_running_loop().time
    started = []
    budgets = []
    provider = documents.embed_texts
    finalize = documents._finish_embedding
    store = documents.repository.store_embeddings
    rate = documents.enforce_rate_limit
    monkeypatch.setattr(documents, "OPERATION_TIMEOUT", 1.5)

    async def wait_admission(*args, **kwargs):
        started.append(clock())
        admission.set()
        await release.wait()
        await rate(*args, **kwargs)

    async def capture_provider(*args, **kwargs):
        budgets.append(kwargs["deadline"])
        assert 0 < kwargs["deadline"] - clock() < 1.5
        assert kwargs["deadline"] <= started[0] + 1.5
        return await provider(*args, **kwargs)

    async def capture_finalization(*args):
        budgets.append(args[-1])
        return await finalize(*args)

    async def pause_after_write(*args, **kwargs):
        await store(*args, **kwargs)
        written.set()
        await asyncio.Future()

    monkeypatch.setattr(documents, "enforce_rate_limit", wait_admission)
    monkeypatch.setattr(documents, "embed_texts", capture_provider)
    monkeypatch.setattr(documents, "_finish_embedding", capture_finalization)
    monkeypatch.setattr(documents.repository, "store_embeddings", pause_after_write)
    task = asyncio.create_task(embed(client, owner, doc))
    try:
        await asyncio.wait_for(admission.wait(), 4)
        release.set()
        await asyncio.wait_for(written.wait(), 4)
        assert len(budgets) == 2 and budgets[0] == budgets[1]
        assert sdk[0].embeddings.create.await_count == 2
        assert (await state(doc))[1] == [None] * 65
        response = await asyncio.wait_for(task, 4)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert (response.status_code, response.json()["code"]) == (504, "embedding_timeout")
    row, vectors = await state(doc)
    assert row.status == "failed" and vectors == [None] * 65


@pytest.mark.parametrize("phase", ["claim", "ready"])
async def test_deadline_after_commit_preserves_durable_state(client, db_session, sdk, monkeypatch, phase):
    owner = await make_user(db_session)
    doc = await upload(db_session, owner)
    committed = asyncio.Event()
    session_type = AsyncSessionLocal.class_
    commit = session_type.commit
    calls = 0
    monkeypatch.setattr(documents, "OPERATION_TIMEOUT", 1)

    async def lose_ack(session):
        nonlocal calls
        calls += 1
        await commit(session)
        if calls == (1 if phase == "claim" else 2):
            committed.set()
            await asyncio.Future()

    def document_session():
        session = AsyncSessionLocal()
        session.commit = lambda: lose_ack(session)
        return session

    monkeypatch.setattr(documents, "AsyncSessionLocal", document_session)
    task = asyncio.create_task(embed(client, owner, doc))
    await asyncio.wait_for(committed.wait(), 4)
    response = await asyncio.wait_for(task, 4)
    assert (response.status_code, response.json()["code"]) == (503, "embedding_state_unavailable")
    row, vectors = await state(doc)
    if phase == "claim":
        assert row.status == "processing" and row.embedding_run_id is not None and vectors == [None]
        sdk[1].assert_not_called()
    else:
        assert row.status == "ready" and vectors[0][0] == 1
        assert (await embed(client, owner, doc)).status_code == 200
        sdk[0].embeddings.create.assert_awaited_once()


@pytest.mark.parametrize("phase", ["preclaim", "closing", "uncertain_close"])
async def test_cancellation_retains_admission_until_known_safe(client, db_session, sdk, monkeypatch, phase):
    owner = await make_user(db_session)
    doc = await upload(db_session, owner)
    provider, factory = sdk
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold(*args, **kwargs):
        entered.set()
        await release.wait()
        if phase == "uncertain_close":
            raise OSError("private cleanup error")

    if phase == "preclaim":
        monkeypatch.setattr(documents, "enforce_rate_limit", hold)
    else:
        provider.close.side_effect = hold

    slots = documents.embedding_slots
    task = asyncio.create_task(documents.embed_document(doc, owner))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        assert slots.acquire(blocking=False)
        assert not slots.acquire(blocking=False)
        slots.release()
        if phase != "preclaim":
            assert (await embed(client, owner, doc)).status_code == 409
    finally:
        release.set()
        outcome, = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(outcome, asyncio.CancelledError)
    row, vectors = await state(doc)
    assert vectors == [None]
    assert row.status == {"preclaim": "parsed", "closing": "failed", "uncertain_close": "processing"}[phase]
    assert await usage_tokens(db_session, owner) == ([] if phase == "preclaim" else [1000])
    if phase == "preclaim":
        factory.assert_not_called()
    assert slots.acquire(blocking=False)
    assert slots.acquire(blocking=False) == (phase != "uncertain_close")
