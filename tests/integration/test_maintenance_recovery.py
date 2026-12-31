import argparse
import asyncio
import runpy
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from app.api.routes import threads
from app.auth.tokens import create_access_token
from app.checkpointer.postgres_saver import setup_checkpointer
from app.core.maintenance import INTERRUPTED_EXECUTION, MaintenanceRefused, maintenance_lock
from app.core.config import settings
from app.db.models import Agent, Approval, BudgetReservation, Document, DocumentUpload, EmailDeliveryReservation, FeatureFlag, IdempotencyKey, Thread, ToolCall, User
from app.db.repository import DocumentRepository
from app.db.session import engine
from app.main import app, lifespan
from app.llm import embeddings
from tests.integration.test_checkpointing import build_test_graph
from tests.unit.test_embeddings import item, reply


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "recover-interrupted.py"
APPROVE = ("--apply", "--workers-stopped", "--resources-stopped")


@pytest.fixture
def maintenance_worker():
    # These tests control actual startup and offline shutdown themselves.
    pass


async def cli(*operation, flags=(), database="foreman_test"):
    assert engine.url.database == "foreman_test"
    args = [sys.executable, str(SCRIPT), "--host", engine.url.host, "--port", str(engine.url.port),
            "--database", database, *flags, *map(str, operation)]
    result = await asyncio.to_thread(subprocess.run, args, capture_output=True, text=True, timeout=25)
    assert "PRIVATE-EVIDENCE" not in result.stdout + result.stderr
    return result


def execution_args(owner, thread, run):
    return "execution", "--user", owner, "--thread", thread, "--run", run


def embedding_args(owner, upload, attempt):
    return "embedding", "--user", owner, "--upload", upload, "--attempt", attempt


async def test_lifespan_contention_loss_and_shutdown(client, setup_and_teardown_db):
    target = execution_args(uuid4(), uuid4(), uuid4())
    with pytest.raises(MaintenanceRefused, match="database identity mismatch"):
        async with maintenance_lock(exclusive=True, database="foreman_wrong"):
            pytest.fail("unexpected database accepted")
    assert (await client.get("/ready")).status_code == 503
    async with maintenance_lock(exclusive=True):
        with pytest.raises(RuntimeError, match="coordination unavailable"):
            async with lifespan(app):
                pytest.fail("worker started during exclusive maintenance")
        assert "conflicting" in (await cli(*target)).stderr
    async with lifespan(app):
        lock = app.state.maintenance_lock
        assert (await client.get("/ready")).status_code == 200
        async with maintenance_lock() as other:
            assert lock.pid != other.pid
            assert "conflicting" in (await cli(*target, flags=APPROVE)).stderr
        async with setup_and_teardown_db.begin() as session:
            assert await session.scalar(text("SELECT pg_terminate_backend(:pid)"), {"pid": lock.pid})
        assert (await client.get("/health")).status_code == 200
        assert (await client.get("/ready")).status_code == 503
        blocked = await client.get("/documents")
        assert blocked.status_code == 503 and blocked.json()["code"] == "maintenance_unavailable"
        # Exclusive lock is available again, but the disconnected worker cannot rejoin.
        async with maintenance_lock(exclusive=True):
            assert (await client.get("/ready")).status_code == 503
    assert app.state.maintenance_lock is None
    async with lifespan(app):
        assert (await client.get("/ready")).status_code == 200
    async with maintenance_lock(exclusive=True):
        await asyncio.sleep(0)


async def seed_user(session):
    row = User(email=f"{uuid4()}@example.test", password_hash="test", is_owner=True)
    session.add(row)
    await session.flush()
    return row.id


def reservation(owner, run, kind):
    return BudgetReservation(user_id=owner, operation_id=run, operation_kind=kind,
                             operation_index=0, provider="openai", model="test",
                             budget_date=datetime.now(timezone.utc).date(), reserved_microusd=90,
                             pricing_snapshot={}, status="uncertain")


async def checkpoint(thread, *, create=False):
    cp = await setup_checkpointer()
    try:
        graph = build_test_graph().compile(checkpointer=cp.saver)
        config = {"configurable": {"thread_id": str(thread)}}
        if create:
            await graph.ainvoke({"counter": 0, "messages": []}, config)
        return await graph.aget_state(config)
    finally:
        await cp.close()


async def test_execution_exact_recovery_and_rollback(client, setup_and_teardown_db, monkeypatch):
    factory = setup_and_teardown_db
    tid, run, another_run, tool_id, approval_id = (uuid4() for _ in range(5))
    async with factory.begin() as session:
        owner, foreign = await seed_user(session), await seed_user(session)
        agent = Agent(user_id=owner, name="test", instructions="test", allowed_tools=[])
        session.add(agent)
        await session.flush()
        session.add(Thread(id=tid, user_id=owner, agent_id=agent.id, status="running", run_id=run,
                           execution_outcome="running"))
        await session.flush()
        tool = ToolCall(id=tool_id, user_id=owner, thread_id=tid, tool_name="send_email",
                        arguments={"test": "PRIVATE-EVIDENCE"})
        session.add(tool)
        await session.flush()
        session.add(Approval(id=approval_id, user_id=owner, thread_id=tid, run_id=run,
                             tool_call_id=tool_id, status="executing", expires_at=datetime.now(timezone.utc)))
        for key, user, operation, attempt, status in [
            ("invoke", owner, "invoke", run, "pending"), ("resume", owner, "resume", run, "pending"),
            ("expire", owner, "expire", run, "pending"), ("complete", owner, "invoke", run, "completed"),
            ("old", owner, "invoke", another_run, "pending"), ("other", owner, "other", run, "pending"),
            ("foreign", foreign, "invoke", run, "pending"), ("uncorrelated", owner, "invoke", None, "pending"),
        ]:
            session.add(IdempotencyKey(user_id=user, thread_id=tid, operation=operation, run_id=attempt,
                                       key_hash=key, request_hash="PRIVATE-EVIDENCE", status=status,
                                       response_body={"value": "PRIVATE-EVIDENCE"} if status == "completed" else None))
        session.add(reservation(owner, run, "invoke"))
        now = datetime.now(timezone.utc)
        session.add(EmailDeliveryReservation(
            user_id=owner, approval_id=approval_id, run_id=run,
            admission_date=now.date(), admitted_at=now, dispatch_started_at=now, outcome="uncertain",
        ))
        (await session.get(FeatureFlag, "INVOKES_ENABLED")).enabled = False

    original = await checkpoint(tid, create=True)
    args = execution_args(owner, tid, run)
    assert "configured database" in (await cli(*args, database="foreman_wrong")).stderr
    assert "verified worker shutdown" in (await cli(*args, flags=("--apply",))).stderr
    async with factory() as observer:
        await observer.execute(text("SELECT 1"))
        assert "other PostgreSQL sessions" in (await cli(*args, flags=APPROVE)).stderr
    for identities in [(foreign, tid, run), (owner, uuid4(), run), (owner, tid, uuid4())]:
        assert "no eligible" in (await cli(*execution_args(*identities), flags=APPROVE)).stderr
    assert (await cli(*args)).returncode == 0

    recovery = runpy.run_path(str(SCRIPT))["recover"]
    globals_ = recovery.__globals__
    reconcile = globals_["reconcile_interrupted_run"]

    async def fail_after_update(*args, **kwargs):
        await reconcile(*args, **kwargs)
        raise RuntimeError("rollback test")

    with monkeypatch.context() as patch:
        patch.setitem(globals_, "reconcile_interrupted_run", fail_after_update)
        with pytest.raises(RuntimeError, match="rollback test"):
            await recovery(argparse.Namespace(host=engine.url.host, port=engine.url.port, database="foreman_test",
                           apply=True, workers_stopped=True, resources_stopped=True,
                           operation="execution", user=owner, thread=tid, run=run))
    async with factory() as session:
        assert (await session.get(Thread, tid)).status == "running"
        records = (await session.scalars(select(IdempotencyKey))).all()
        assert sum(row.status == "pending" for row in records) == 7

    applied = await cli(*args, flags=APPROVE)
    assert applied.returncode == 0, applied.stderr
    assert "no eligible" in (await cli(*args, flags=APPROVE)).stderr
    async with factory() as session:
        row = await session.get(Thread, tid)
        assert (row.status, row.execution_outcome, row.execution_error_code, row.run_id, row.user_id) == (
            "blocked", "outcome_unknown", INTERRUPTED_EXECUTION, run, owner)
        records = {r.key_hash: r for r in (await session.scalars(select(IdempotencyKey))).all()}
        assert {k for k, v in records.items() if v.status == "outcome_unknown"} == {"invoke", "resume", "expire"}
        assert records["complete"].status == "completed"
        assert records["complete"].response_body == {"value": "PRIVATE-EVIDENCE"}
        assert {k for k, v in records.items() if v.status == "pending"} == {"old", "other", "foreign", "uncorrelated"}
        assert (await session.get(Approval, approval_id)).status == "executing"
        assert (await session.get(ToolCall, tool_id)).arguments == {"test": "PRIVATE-EVIDENCE"}
        ledger = (await session.scalars(select(BudgetReservation))).one()
        assert (ledger.operation_id, ledger.status, ledger.reserved_microusd) == (run, "uncertain", 90)
        email = (await session.scalars(select(EmailDeliveryReservation))).one()
        assert (email.approval_id, email.outcome, email.settled_at) == (approval_id, "uncertain", None)
        assert email.dispatch_started_at is not None
        assert not (await session.get(FeatureFlag, "INVOKES_ENABLED")).enabled
    assert await checkpoint(tid) == original

    forbidden = AsyncMock(side_effect=AssertionError("must not enter checkpoint or execution paths"))
    monkeypatch.setattr(threads, "get_checkpointer", forbidden)
    async with lifespan(app):
        headers = {"Authorization": f"Bearer {create_access_token(owner)}"}
        assert (await client.post(f"/threads/{tid}/recover", headers=headers, json={"run_id": str(run)})).status_code == 409
        assert (await client.post(f"/threads/{tid}/invoke", headers=headers, json={"message": "test"})).status_code == 409
    forbidden.assert_not_called()


async def test_embedding_recovery_preserves_vectors_attempts_and_exposure(client, setup_and_teardown_db, monkeypatch):
    factory = setup_and_teardown_db
    repository = DocumentRepository()
    attempt, partial_attempt, foreign_attempt, legacy_id = (uuid4() for _ in range(4))
    async with factory.begin() as session:
        owner, foreign, third = [await seed_user(session) for _ in range(3)]
        ids = []
        for user, status, run, has_vec in [
            (owner, "processing", attempt, False), (third, "processing", partial_attempt, True),
            (foreign, "processing", foreign_attempt, False), (owner, "ready", uuid4(), True),
        ]:
            upload = await repository.create_upload_with_chunks(
                session, user_id=user, filename="PRIVATE-EVIDENCE", content_type="text/plain", size_bytes=1,
                chunks=[{"chunk_index": 0, "content": "PRIVATE-EVIDENCE"}], status=status,
            )
            upload.embedding_run_id = run
            if status == "ready":
                upload.embedding_model = "text-embedding-3-small"
            if has_vec:
                chunks = await repository.embedding_chunks(session, upload)
                await repository.store_embeddings(session, upload, chunks, [[1.0] + [0.0] * 1535])
            ids.append(upload.id)
        session.add(Document(id=legacy_id, user_id=owner, filename="legacy", content="PRIVATE-EVIDENCE",
                             embedding=[1.0] + [0.0] * 1535))
        session.add(reservation(owner, attempt, "document"))

    target, partial, unrelated, ready = ids
    args = embedding_args(owner, target, attempt)
    assert (await cli(*args)).returncode == 0
    for identities in [(foreign, target, attempt), (owner, uuid4(), attempt), (owner, target, uuid4()),
                       (owner, unrelated, foreign_attempt), (owner, ready, uuid4())]:
        assert "no eligible" in (await cli(*embedding_args(*identities), flags=APPROVE)).stderr
    refused = await cli(*embedding_args(third, partial, partial_attempt), flags=APPROVE)
    assert refused.returncode == 1 and "inconsistent" in refused.stderr
    async with factory() as session:
        assert (await session.get(DocumentUpload, target)).status == "processing"
    applied = await cli(*args, flags=APPROVE)
    assert applied.returncode == 0, applied.stderr
    assert "no eligible" in (await cli(*args, flags=APPROVE)).stderr
    async with factory() as session:
        rows = {row.id: row for row in (await session.scalars(select(DocumentUpload))).all()}
        assert (rows[target].status, rows[target].embedding_run_id, rows[target].embedding_model) == ("failed", attempt, None)
        assert (rows[partial].status, rows[partial].embedding_run_id) == ("processing", partial_attempt)
        assert (rows[unrelated].status, rows[unrelated].embedding_run_id) == ("processing", foreign_attempt)
        assert rows[ready].status == "ready" and rows[ready].embedding_model == "text-embedding-3-small"
        vectors = {row.upload_id: row.embedding for row in (await session.scalars(select(Document))).all()}
        assert vectors[target] is None and vectors[unrelated] is None
        assert all(list(vectors[key]) == [1.0] + [0.0] * 1535 for key in (ready, partial, None))
        ledger = (await session.scalars(select(BudgetReservation))).one()
        assert (ledger.operation_id, ledger.status, ledger.reserved_microusd) == (attempt, "uncertain", 90)

    create = AsyncMock(return_value=reply([item(0)], {"prompt_tokens": 1000}))
    monkeypatch.setattr(settings, "openai_api_key", "synthetic-embedding-test-only")
    sdk = SimpleNamespace(embeddings=SimpleNamespace(with_raw_response=SimpleNamespace(create=create)), close=AsyncMock())
    monkeypatch.setattr(embeddings, "AsyncOpenAI", lambda **_: sdk)
    async with lifespan(app):
        response = await client.post(f"/documents/{target}/embed", headers={
            "Authorization": f"Bearer {create_access_token(owner)}",
        })
        assert response.status_code == 200, response.text
    create.assert_awaited_once()
    async with factory() as session:
        recovered = await session.get(DocumentUpload, target)
        assert recovered.embedding_run_id != attempt and recovered.status == "ready"
        ledger = {row.operation_id: row for row in (await session.scalars(select(BudgetReservation))).all()}
        assert set(ledger) == {attempt, recovered.embedding_run_id}
        assert ledger[attempt].status == "uncertain" and ledger[recovered.embedding_run_id].status == "settled"


@pytest.mark.parametrize("held", [False, True])
async def test_shutdown_reports_real_connection_ownership(held):
    connection = None
    driver = None
    try:
        if held:
            with pytest.raises(RuntimeError, match="Shutdown incomplete"):
                async with lifespan(app):
                    connection = await engine.connect()
                    driver = (await connection.get_raw_connection()).driver_connection
                    await connection.execute(text("SELECT 1"))
        else:
            async with lifespan(app):
                connection = await engine.connect()
                driver = (await connection.get_raw_connection()).driver_connection
                await connection.execute(text("SELECT 1"))
                await connection.close()
    finally:
        if connection is not None:
            try:
                if not connection.closed:
                    await connection.invalidate()
            finally:
                await connection.close()
        if driver is not None:
            assert driver.closed
