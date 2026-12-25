import asyncio
import os
import runpy
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from sqlalchemy import delete, event, func, inspect, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import budget
from app.core.config import settings
from app.db.models import BudgetReservation as Ledger, FeatureFlag, UsageLog, User

pytestmark = pytest.mark.asyncio


async def user(session, *, owner=True, expired=False):
    row = User(email=f"{uuid4()}@test.invalid", password_hash="unused", is_owner=owner,
               is_demo=not owner, demo_expires_at=datetime.now(timezone.utc) +
               timedelta(days=-1 if expired else 1))
    session.add(row)
    await session.commit()
    return budget.PaidOperation(row.id, uuid4(), "chat")


async def admit(op):
    return await budget.reserve(op, "openai", "gpt-4", 1, 1)  # 90 micro-USD


@pytest.mark.parametrize("shared_platform", [False, True])
async def test_concurrent_last_reservation(db_session, monkeypatch, shared_platform):
    a = await user(db_session)
    b = await user(db_session) if shared_platform else replace(a, operation_id=uuid4())
    monkeypatch.setattr(settings, "platform_daily_budget_microusd" if shared_platform
                        else "owner_daily_budget_microusd", 90)
    # Hold the serialization row until both independent workers are waiting.
    await db_session.execute(select(FeatureFlag).with_for_update())
    tasks = [asyncio.create_task(admit(op)) for op in (a, b)]
    async with asyncio.timeout(6):
        while (await db_session.scalar(text(
            "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
            "AND pid<>pg_backend_pid() AND wait_event_type='Lock' AND query LIKE '%feature_flags%'"
        ))) < 2:
            await db_session.execute(text("SELECT pg_stat_clear_snapshot()"))
            await asyncio.sleep(0.02)
    await db_session.commit()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    failures = [r for r in results if isinstance(r, BaseException)]
    assert len(failures) == 1 and failures[0].status_code == 429
    assert failures[0].detail == {"code": "platform_budget_exceeded" if shared_platform else "user_budget_exceeded"}
    assert await db_session.scalar(select(func.sum(Ledger.reserved_microusd))) == 90


async def test_duplicate_unknown_and_cross_user(db_session):
    a = await user(db_session)
    b = await user(db_session)
    identity = await admit(a)
    with pytest.raises(budget.BudgetError, match="budget_reservation_uncertain"):
        await admit(a)
    with pytest.raises(budget.BudgetError, match="budget_reservation_uncertain"):
        await budget.settle(replace(a, user_id=b.user_id), identity, (0, 0))
    assert await budget.settle(a, identity, None) == "uncertain"
    assert await budget.settle(a, identity, (0, 0)) == "uncertain"
    with pytest.raises(budget.BudgetError):
        await admit(replace(a, index=1))
    row = await db_session.get(Ledger, identity)
    assert row.reserved_microusd == 90 and row.settled_microusd is None


async def test_original_day_settlement_and_deletion(db_session):
    from app.db.session import engine

    a = await user(db_session)
    today = await db_session.scalar(text("SELECT (clock_timestamp() AT TIME ZONE 'UTC')::date"))
    yesterday = today - timedelta(days=1)
    locked = False

    def snapshot(conn, cursor, statement, params, context, many):
        nonlocal locked
        if "feature_flags" in statement and "FOR UPDATE" in statement:
            locked = True
        if statement == "SELECT (clock_timestamp() AT TIME ZONE 'UTC')::date":
            assert locked
            return "SELECT %s::date", (yesterday,)
        return statement, params

    event.listen(engine.sync_engine, "before_cursor_execute", snapshot, retval=True)
    try:
        identity = await admit(a)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", snapshot)
    assert (await db_session.get(Ledger, identity)).budget_date == yesterday
    next_day = await admit(replace(a, operation_id=uuid4()))
    assert (await db_session.get(Ledger, next_day)).budget_date > yesterday
    await db_session.execute(delete(User).where(User.id == a.user_id))
    await db_session.execute(update(FeatureFlag).values(enabled=False))
    await db_session.commit()
    results = await asyncio.gather(*(budget.settle(a, identity, (1, 0)) for _ in range(2)))
    assert results == ["settled", "settled"]
    row = await db_session.get(Ledger, identity, populate_existing=True)
    assert (row.budget_date, row.settled_microusd) == (yesterday, 30)


async def test_invalid_estimates_and_evidence(db_session):
    op = await user(db_session)
    for kind, model, counts in [
        ("chat", "gpt-4", (0, 0)), ("synthesis", "gpt-4", (1, 0)),
        ("query", "text-embedding-3-small", (0, 0)),
        ("document", "text-embedding-3-small", (1, 1)), ("chat", "gpt-4", (True, 1)),
    ]:
        with pytest.raises(budget.BudgetError, match="budget_unavailable"):
            await budget.reserve(replace(op, kind=kind), "openai", model, *counts)
    assert await db_session.scalar(select(func.count()).select_from(Ledger)) == 0
    for evidence in (None, True, 1, "12", {0: 0, 1: 0}, [], (0,), (1, 2, 3),
                     (0, 0), (0, 1),
                     (False, 0), (0, 0.0), (1, -1), iter([0, 0])):
        stage = replace(op, operation_id=uuid4())
        identity = await admit(stage)
        assert await budget.settle(stage, identity, evidence) == "uncertain"
        row = await db_session.get(Ledger, identity)
        assert row.settled_microusd is None and row.reserved_microusd == 90


async def test_lost_settlement_ack_stops_caller(db_session, monkeypatch):
    op = await user(db_session)
    identity = await admit(op)
    commit = AsyncSession.commit

    async def lost(session):
        await commit(session)
        raise ConnectionError

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", lost)
        with pytest.raises(budget.BudgetError, match="budget_reservation_uncertain"):
            await budget.settle(op, identity, (1, 0))
    assert (await db_session.get(Ledger, identity)).settled_microusd == 30
    with pytest.raises(budget.BudgetError, match="budget_reservation_uncertain"):
        await admit(op)


async def test_repeated_cancellation_waits_for_reservation_cleanup(db_session, monkeypatch):
    op = await user(db_session)
    entered, release = asyncio.Event(), asyncio.Event()
    close = AsyncSession.close

    async def delayed(session):
        entered.set()
        await release.wait()
        await close(session)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "close", delayed)
        task = asyncio.create_task(admit(op))
        try:
            await asyncio.wait_for(entered.wait(), 4)
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    with pytest.raises(budget.BudgetError, match="budget_reservation_uncertain"):
        await admit(replace(op, index=1))
    row = (await db_session.scalars(select(Ledger))).one()
    assert row.status == "reserved" and row.settled_microusd is None


async def test_overrun_disables_admission(db_session):
    a = await user(db_session)
    identity = await admit(a)
    assert await budget.settle(a, identity, (2, 2)) == "overrun"
    with pytest.raises(budget.BudgetError, match="invokes_disabled"):
        await admit(replace(a, operation_id=uuid4()))
    assert (await db_session.get(Ledger, identity)).settled_microusd == 180


async def test_zero_and_demo_expiry(db_session, monkeypatch):
    op = await user(db_session, owner=False)
    monkeypatch.setattr(settings, "demo_daily_budget_microusd", 0)
    with pytest.raises(budget.BudgetError, match="user_budget_exceeded"):
        await admit(op)
    expired = await user(db_session, owner=False, expired=True)
    with pytest.raises(HTTPException, match="demo_expired"):
        await admit(expired)
    monkeypatch.setattr(settings, "platform_daily_budget_microusd", 0)
    with pytest.raises(budget.BudgetError, match="platform_budget_exceeded"):
        await admit(await user(db_session))


async def test_lost_admission_ack_persists_across_processes(db_session, monkeypatch):
    op = await user(db_session)
    commit = AsyncSession.commit

    async def lost(session):
        await commit(session)
        raise RuntimeError("private-db-failure")

    with monkeypatch.context() as m:
        m.setattr(AsyncSession, "commit", lost)
        with pytest.raises(budget.BudgetError, match="budget_reservation_uncertain"):
            await admit(op)
    with pytest.raises(budget.BudgetError, match="budget_reservation_uncertain"):
        await admit(op)
    script = (
        "import os, sqlalchemy as sa; engine=sa.create_engine(os.environ['TEST_DATABASE_URL']); "
        "conn=engine.connect(); assert conn.scalar(sa.text('select current_database()'))=='foreman_test'; "
        "assert conn.execute(sa.text('select status,reserved_microusd from budget_reservations')).one()==('reserved',90)"
    )
    subprocess.run([sys.executable, "-c", script], env=os.environ.copy(), check=True, timeout=20)


async def test_disposable_migration_cycle_preserves_legacy(db_session):
    op = await user(db_session)
    log = UsageLog(user_id=op.user_id, provider="legacy", model="legacy", input_tokens=32)
    db_session.add(log)
    await db_session.commit()
    migration = runpy.run_path("alembic/versions/b007a_budget_reservations.py")
    assert migration["down_revision"] == "b006a_embedding_lifecycle"
    def schema(connection):
        table = Ledger.__tablename__
        inspector = inspect(connection)
        return (
            [(c["name"], str(c["type"]), c["nullable"], c["default"]) for c in inspector.get_columns(table)],
            inspector.get_indexes(table), inspector.get_unique_constraints(table),
            inspector.get_pk_constraint(table), inspector.get_check_constraints(table),
            inspector.get_foreign_keys(table),
        )

    def cycle(connection):
        orm = schema(connection)
        with Operations.context(MigrationContext.configure(connection)):
            for action in ("downgrade", "upgrade", "downgrade", "upgrade"):
                migration[action]()
                if action == "upgrade":
                    assert schema(connection) == orm
    await (await db_session.connection()).run_sync(cycle)
    await db_session.commit()
    assert await db_session.get(User, op.user_id, populate_existing=True)
    assert (await db_session.get(UsageLog, log.id, populate_existing=True)).input_tokens == 32
    identity = await admit(op)
    for values in ({"status": "invalid"}, {"status": "settled"}, {"settled_microusd": -1},
                   {"status": "overrun", "settled_at": func.now(), "settled_microusd": 0}):
        with pytest.raises(IntegrityError):
            async with db_session.begin_nested():
                await db_session.execute(update(Ledger).where(Ledger.id == identity).values(**values))
