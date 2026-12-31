import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.agents import execution
from app.agents.graph import compile_agent_graph
from app.api.routes import threads
from app.auth.tokens import create_access_token
from app.checkpointer.postgres_saver import get_checkpointer
from app.core.config import settings
from app.db.models import Agent, Approval, Thread, ToolCall, User
from app.db.repository import AgentRepository, ApprovalRepository, ThreadRepository
from app.llm.models import LLMResponse, ToolCall as LLMToolCall, Usage

pytestmark = pytest.mark.asyncio


async def _interrupted_pg_thread(db_session, monkeypatch, *, demo_expired=False, calls=1):
    user = User(
        email=f"{uuid4()}@example.test",
        password_hash="test",
        is_owner=not demo_expired,
        is_demo=demo_expired,
        demo_expires_at=(
            datetime.now(timezone.utc) - timedelta(hours=1)
            if demo_expired else None
        ),
    )
    db_session.add(user)
    await db_session.flush()
    agent = Agent(user_id=user.id, name="Test", instructions="Test", allowed_tools=["send_email"])
    db_session.add(agent)
    await db_session.flush()
    thread = Thread(user_id=user.id, agent_id=agent.id)
    db_session.add(thread)
    await db_session.commit()

    tool_calls = [
        LLMToolCall(
            id=f"call_{i}",
            name="send_email",
            arguments={"to": f"user{i}@example.test", "subject": "Hi", "body": "Test"},
        )
        for i in range(calls)
    ]
    gateway = AsyncMock()
    gateway.chat.return_value = LLMResponse(
        content="",
        tool_calls=tool_calls,
        model="mock",
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "checkpoint_auto_setup", False)
    cp = get_checkpointer()
    await cp.setup()
    try:
        graph = compile_agent_graph(cp.saver, gateway=gateway, model="mock")
        result = await execution.invoke_thread(
            db_session, thread_id=thread.id, user_id=user.id, message="Send email", graph=graph,
        )
    finally:
        await cp.close()
    return user.id, thread.id, UUID(result["run_id"]), [UUID(aid) for aid in result["approval_ids"]]


async def test_expired_approval_resolution_and_history_preservation(db_session, setup_and_teardown_db, client, monkeypatch):
    owner, tid, run_id, approval_ids = await _interrupted_pg_thread(db_session, monkeypatch)
    async with setup_and_teardown_db() as s:
        other = User(email=f"{uuid4()}@example.test", password_hash="test", is_owner=True)
        s.add(other)
        approval = await s.get(Approval, approval_ids[0])
        approval.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        await s.commit()
        other_id = other.id

    headers = {"Authorization": f"Bearer {create_access_token(owner)}"}
    stranger = {"Authorization": f"Bearer {create_access_token(other_id)}"}
    payload = {"run_id": str(run_id), "approval_ids": [str(a) for a in approval_ids]}

    # Expired approval cannot authorize execution.
    r = await client.post(f"/threads/{tid}/resume", headers=headers, json={**payload, "decision": True})
    assert r.status_code == 409

    # Track checkpointer allocation to ensure ownership/run checks precede it (REV-06).
    allocations = 0
    real_get_checkpointer = threads.get_checkpointer

    def counted_checkpointer():
        nonlocal allocations
        allocations += 1
        return real_get_checkpointer()

    monkeypatch.setattr(threads, "get_checkpointer", counted_checkpointer)

    # Real second authenticated tenant cannot expire another user's approvals.
    r = await client.post(f"/threads/{tid}/approvals/expire", headers=stranger, json=payload)
    assert r.status_code == 404
    assert allocations == 0

    # Wrong run_id rejected before checkpointer allocation.
    r = await client.post(f"/threads/{tid}/approvals/expire", headers=headers, json={**payload, "run_id": str(uuid4())})
    assert r.status_code == 409
    assert allocations == 0

    # Explicit expiration resolves safely using persistent PostgreSQL checkpoint.
    r = await client.post(f"/threads/{tid}/approvals/expire", headers=headers, json=payload)
    assert r.status_code == 200
    assert allocations == 1
    assert r.json() == {
        "thread_id": str(tid),
        "status": "idle",
        "run_id": str(run_id),
        "execution_outcome": "expired",
        "approval_ids": [str(a) for a in approval_ids],
    }

    async with setup_and_teardown_db() as s:
        thread = await s.get(Thread, tid)
        approval = await s.get(Approval, approval_ids[0])
        call = await s.get(ToolCall, approval.tool_call_id)
        assert (thread.status, thread.execution_outcome, thread.execution_error_code) == ("idle", "expired", None)
        assert approval.status == "expired"
        assert approval.decided_at is not None
        assert approval.execution_started_at is None
        assert approval.executed_at is None
        assert call.result is None

    cp = get_checkpointer()
    await cp.setup()
    try:
        snap = await compile_agent_graph(cp.saver).aget_state({"configurable": {"thread_id": str(tid)}})
        assert not snap.next
        assert not snap.tasks
    finally:
        await cp.close()


async def test_unexpired_approval_cannot_be_expired(db_session, setup_and_teardown_db, client, monkeypatch):
    owner, tid, run_id, approval_ids = await _interrupted_pg_thread(db_session, monkeypatch)
    headers = {"Authorization": f"Bearer {create_access_token(owner)}"}
    r = await client.post(
        f"/threads/{tid}/approvals/expire",
        headers=headers,
        json={"run_id": str(run_id), "approval_ids": [str(a) for a in approval_ids]},
    )
    assert r.status_code == 409
    async with setup_and_teardown_db() as s:
        approval = await s.get(Approval, approval_ids[0])
        thread = await s.get(Thread, tid)
        assert approval.status == "pending"
        assert thread.status == "waiting_approval"


async def test_rejection_and_expiration_allowed_after_demo_expiry(db_session, setup_and_teardown_db, client, monkeypatch):
    owner, tid, run_id, approval_ids = await _interrupted_pg_thread(db_session, monkeypatch, demo_expired=True)
    headers = {"Authorization": f"Bearer {create_access_token(owner)}"}
    payload = {"run_id": str(run_id), "approval_ids": [str(a) for a in approval_ids]}

    # Approving after demo expiry is denied.
    r = await client.post(f"/threads/{tid}/resume", headers=headers, json={**payload, "decision": True})
    assert r.status_code == 403

    # Rejection after demo expiry succeeds and is durably 'rejected'.
    r = await client.post(f"/threads/{tid}/resume", headers=headers, json={**payload, "decision": False})
    assert r.status_code == 200
    async with setup_and_teardown_db() as s:
        approval = await s.get(Approval, approval_ids[0])
        thread = await s.get(Thread, tid)
        assert approval.status == "rejected"
        assert thread.execution_outcome == "rejected"

    # Explicit expiration after demo expiry succeeds without tool execution (REV-03).
    exp_owner, exp_tid, exp_run_id, exp_approval_ids = await _interrupted_pg_thread(
        db_session, monkeypatch, demo_expired=True
    )
    async with setup_and_teardown_db() as s:
        approval = await s.get(Approval, exp_approval_ids[0])
        approval.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        await s.commit()

    exp_headers = {"Authorization": f"Bearer {create_access_token(exp_owner)}"}
    exp_payload = {"run_id": str(exp_run_id), "approval_ids": [str(a) for a in exp_approval_ids]}

    r = await client.post(f"/threads/{exp_tid}/resume", headers=exp_headers, json={**exp_payload, "decision": True})
    assert r.status_code == 403

    audit_spy = AsyncMock()
    monkeypatch.setattr(execution, "execute_audited", audit_spy)
    r = await client.post(f"/threads/{exp_tid}/approvals/expire", headers=exp_headers, json=exp_payload)
    assert r.status_code == 200
    assert r.json() == {
        "thread_id": str(exp_tid),
        "status": "idle",
        "run_id": str(exp_run_id),
        "execution_outcome": "expired",
        "approval_ids": [str(a) for a in exp_approval_ids],
    }
    audit_spy.assert_not_awaited()
    async with setup_and_teardown_db() as s:
        approval = await s.get(Approval, exp_approval_ids[0])
        call = await s.get(ToolCall, approval.tool_call_id)
        thread = await s.get(Thread, exp_tid)
        assert (thread.status, thread.execution_outcome, thread.execution_error_code) == ("idle", "expired", None)
        assert approval.status == "expired"
        assert approval.decided_at is not None
        assert approval.execution_started_at is None
        assert approval.executed_at is None
        assert call.result is None


async def test_concurrent_approval_and_expiration_only_one_succeeds(db_session, setup_and_teardown_db, monkeypatch):
    owner, tid, run_id, approval_ids = await _interrupted_pg_thread(db_session, monkeypatch)
    # Place expires_at slightly ahead so both approval and expiration genuinely race the boundary.
    async with setup_and_teardown_db() as s:
        approval = await s.get(Approval, approval_ids[0])
        approval.expires_at = datetime.now(timezone.utc) + timedelta(milliseconds=250)
        await s.commit()

    barrier = asyncio.Barrier(2)

    async def run_op(expire: bool):
        cp = get_checkpointer()
        await cp.setup()
        try:
            graph = compile_agent_graph(cp.saver)
            async with setup_and_teardown_db() as s:
                await barrier.wait()
                return await execution.resume_thread(
                    s, thread_id=tid, user_id=owner, run_id=run_id,
                    approval_ids=approval_ids, decision=not expire,
                    graph=graph, expire=expire,
                )
        finally:
            await cp.close()

    results = await asyncio.gather(run_op(False), run_op(True), return_exceptions=True)
    successes = [r for r in results if isinstance(r, dict)]
    conflicts = [r for r in results if isinstance(r, HTTPException) and r.status_code == 409]
    assert len(successes) == 1
    assert len(conflicts) == 1
    assert conflicts[0].detail["code"] in {"approval_not_resumable", "thread_not_waiting"}

    async with setup_and_teardown_db() as s:
        approval = await s.get(Approval, approval_ids[0])
        call = await s.get(ToolCall, approval.tool_call_id)
        thread = await s.get(Thread, tid)
        if successes[0].get("execution_outcome") == "expired":
            assert approval.status == "expired"
            assert (thread.status, thread.execution_outcome) == ("idle", "expired")
            assert approval.execution_started_at is None
            assert approval.executed_at is None
            assert call.result is None
        else:
            assert successes[0]["approval_decision"] is True
            assert approval.status == "approved"
            assert (thread.status, thread.execution_outcome) == ("idle", "completed")
            assert approval.execution_started_at is not None
            assert approval.executed_at is not None
            assert call.result["status"] == "mocked"


@pytest.mark.parametrize("winner", ["approve", "expire"])
async def test_approval_expiration_boundary_row_lock_contention(
    db_session, setup_and_teardown_db, monkeypatch, winner
):
    owner, tid, run_id, approval_ids = await _interrupted_pg_thread(db_session, monkeypatch)
    aid = approval_ids[0]
    repo = ApprovalRepository()
    now = datetime.now(timezone.utc)
    boundary = now + timedelta(milliseconds=250) if winner == "approve" else now - timedelta(milliseconds=50)
    async with setup_and_teardown_db() as s:
        approval = await s.get(Approval, aid)
        approval.expires_at = boundary
        await s.commit()

    async with setup_and_teardown_db() as s_first, setup_and_teardown_db() as s_second:
        if winner == "approve":
            assert await repo.decide_pending(
                s_first, approval_id=aid, thread_id=tid, user_id=owner, run_id=run_id, decision=True,
            )
            # Cross expires_at while s_first holds the uncommitted approval row lock.
            await asyncio.sleep(0.35)
            contender = asyncio.create_task(repo.expire_pending(
                s_second, approval_id=aid, thread_id=tid, user_id=owner, run_id=run_id,
            ))
        else:
            assert await repo.expire_pending(
                s_first, approval_id=aid, thread_id=tid, user_id=owner, run_id=run_id,
            )
            # Simulate decide_pending carrying a pre-boundary timestamp into row-lock wait.
            contender = asyncio.create_task(repo.decide_pending(
                s_second, approval_id=aid, thread_id=tid, user_id=owner, run_id=run_id,
                decision=True, now=boundary - timedelta(milliseconds=50),
            ))

        await asyncio.sleep(0.05)
        assert not contender.done()
        await s_first.commit()
        assert await asyncio.wait_for(contender, timeout=5) is False
        await s_second.rollback()

    async with setup_and_teardown_db() as s:
        approval = await s.get(Approval, aid)
        assert approval.status == ("approved" if winner == "approve" else "expired")
        assert approval.decided_at is not None
        assert approval.execution_started_at is None
        assert approval.executed_at is None


async def test_resume_admission_timeout_returns_504(db_session, client, monkeypatch):
    owner, tid, run_id, approval_ids = await _interrupted_pg_thread(db_session, monkeypatch)

    async def hang():
        from app.core.rate_limiter import active_timeout

        deadline = active_timeout.get()
        assert deadline is not None
        deadline.reschedule(asyncio.get_running_loop().time())
        await asyncio.sleep(0)
        pytest.fail("The setup deadline did not cancel the request")

    cp = SimpleNamespace(setup=AsyncMock(side_effect=hang), close=AsyncMock(), saver=None)
    factory = Mock(return_value=cp)
    monkeypatch.setattr(threads, "get_checkpointer", factory)
    headers = {"Authorization": f"Bearer {create_access_token(owner)}"}
    r = await asyncio.wait_for(
        client.post(
            f"/threads/{tid}/resume",
            headers=headers,
            json={"run_id": str(run_id), "approval_ids": [str(a) for a in approval_ids], "decision": True},
        ),
        timeout=5,
    )
    assert r.status_code == 504
    assert r.json()["code"] == "resume_timeout"
    factory.assert_called_once_with()
    cp.setup.assert_awaited_once()
    cp.close.assert_awaited_once()


async def test_partial_batch_execution_never_reports_completed(db_session, setup_and_teardown_db, monkeypatch):
    owner, tid, run_id, approval_ids = await _interrupted_pg_thread(db_session, monkeypatch, calls=2)
    assert len(approval_ids) == 2

    calls = 0
    async def partial_audit(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"status": "mocked", "to": kwargs["arguments"]["to"]}
        raise RuntimeError("second email failed")

    monkeypatch.setattr(execution, "execute_audited", partial_audit)
    cp = get_checkpointer()
    await cp.setup()
    try:
        graph = compile_agent_graph(cp.saver)
        with pytest.raises(RuntimeError, match="second email failed"):
            await execution.resume_thread(
                db_session, thread_id=tid, user_id=owner, run_id=run_id,
                approval_ids=approval_ids, decision=True, graph=graph,
            )
    finally:
        await cp.close()

    async with setup_and_teardown_db() as s:
        thread = await s.get(Thread, tid)
        assert (thread.status, thread.execution_outcome, thread.execution_error_code) == (
            "blocked", "outcome_unknown", "execution_failed"
        )
        rows = (await s.execute(
            select(Approval, ToolCall)
            .join(ToolCall, Approval.tool_call_id == ToolCall.id)
            .where(Approval.run_id == run_id)
        )).all()
        executed = [(a, tc) for a, tc in rows if a.executed_at is not None]
        incomplete = [(a, tc) for a, tc in rows if a.executed_at is None]
        assert len(executed) == 1
        assert len(incomplete) == 1
        assert executed[0][0].execution_started_at is not None
        assert executed[0][1].result["status"] == "mocked"
        assert incomplete[0][0].execution_started_at is not None
        assert incomplete[0][1].result is None

    # Attempting to resume again must fail closed and never replay.
    cp2 = get_checkpointer()
    await cp2.setup()
    try:
        with pytest.raises(HTTPException) as exc:
            await execution.resume_thread(
                db_session, thread_id=tid, user_id=owner, run_id=run_id,
                approval_ids=approval_ids, decision=True, graph=compile_agent_graph(cp2.saver),
            )
        assert exc.value.status_code == 409
    finally:
        await cp2.close()
    assert calls == 2


async def test_mixed_expired_batch_resolution_and_atomicity(db_session, setup_and_teardown_db, client, monkeypatch):
    owner, tid, run_id, approval_ids = await _interrupted_pg_thread(db_session, monkeypatch, calls=2)
    expired_id, unexpired_id = approval_ids
    async with setup_and_teardown_db() as s:
        a_exp = await s.get(Approval, expired_id)
        a_exp.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        await s.commit()

    headers = {"Authorization": f"Bearer {create_access_token(owner)}"}
    payload = {"run_id": str(run_id), "approval_ids": [str(a) for a in approval_ids]}
    audit_spy = AsyncMock()
    monkeypatch.setattr(execution, "execute_audited", audit_spy)

    # Mixed batch cannot approve or explicitly expire.
    assert (await client.post(f"/threads/{tid}/resume", headers=headers, json={**payload, "decision": True})).status_code == 409
    assert (await client.post(f"/threads/{tid}/approvals/expire", headers=headers, json=payload)).status_code == 409

    # Atomicity: if the second row update fails during mixed rejection, neither row changes.
    real_decide = ApprovalRepository.decide_pending
    monkeypatch.setattr(ApprovalRepository, "decide_pending", AsyncMock(return_value=False))
    cp = get_checkpointer()
    await cp.setup()
    try:
        with pytest.raises(HTTPException) as exc:
            await execution.resume_thread(
                db_session, thread_id=tid, user_id=owner, run_id=run_id,
                approval_ids=approval_ids, decision=False, graph=compile_agent_graph(cp.saver),
            )
        assert exc.value.status_code == 409
    finally:
        await cp.close()
    monkeypatch.setattr(ApprovalRepository, "decide_pending", real_decide)

    async with setup_and_teardown_db() as s:
        for aid in approval_ids:
            row = await s.get(Approval, aid)
            assert row.status == "pending"
            assert row.decided_at is None
        assert (await s.get(Thread, tid)).status == "waiting_approval"

    # Explicit rejection resolves mixed batch atomically with distinct outcomes and no tool execution.
    r = await client.post(f"/threads/{tid}/resume", headers=headers, json={**payload, "decision": False})
    assert r.status_code == 200
    assert r.json() == {
        "thread_id": str(tid),
        "status": "idle",
        "run_id": str(run_id),
        "approval_decision": False,
        "email_deliveries": [{
            "approval_id": str(unexpired_id),
            "delivery_mode": "simulated",
            "delivery_outcome": "rejected",
        }],
    }
    audit_spy.assert_not_awaited()

    async with setup_and_teardown_db() as s:
        a_exp = await s.get(Approval, expired_id)
        a_unexp = await s.get(Approval, unexpired_id)
        tc_exp = await s.get(ToolCall, a_exp.tool_call_id)
        tc_unexp = await s.get(ToolCall, a_unexp.tool_call_id)
        thread = await s.get(Thread, tid)
        assert a_exp.status == "expired"
        assert a_unexp.status == "rejected"
        assert a_exp.decided_at is not None and a_unexp.decided_at is not None
        assert a_exp.execution_started_at is None and a_unexp.execution_started_at is None
        assert a_exp.executed_at is None and a_unexp.executed_at is None
        assert tc_exp.result is None and tc_unexp.result is None
        assert (thread.status, thread.execution_outcome, thread.execution_error_code) == (
            "idle", "rejected_with_expired", None
        )


async def test_all_expired_batch_rejected_records_expired_outcome(db_session, setup_and_teardown_db, client, monkeypatch):
    owner, tid, run_id, approval_ids = await _interrupted_pg_thread(db_session, monkeypatch, calls=2)
    async with setup_and_teardown_db() as s:
        for aid in approval_ids:
            row = await s.get(Approval, aid)
            row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
        await s.commit()

    audit_spy = AsyncMock()
    monkeypatch.setattr(execution, "execute_audited", audit_spy)
    headers = {"Authorization": f"Bearer {create_access_token(owner)}"}
    r = await client.post(
        f"/threads/{tid}/resume",
        headers=headers,
        json={"run_id": str(run_id), "approval_ids": [str(a) for a in approval_ids], "decision": False},
    )
    assert r.status_code == 200
    audit_spy.assert_not_awaited()
    async with setup_and_teardown_db() as s:
        for aid in approval_ids:
            assert (await s.get(Approval, aid)).status == "expired"
        thread = await s.get(Thread, tid)
        assert (thread.status, thread.execution_outcome) == ("idle", "expired")


@pytest.mark.parametrize("shape", ["incomplete", "duplicate_same_len", "duplicate_extra"])
@pytest.mark.parametrize("mode", ["approve", "reject", "expire"])
async def test_incomplete_and_duplicate_approval_ids_rejected_atomically(
    db_session, setup_and_teardown_db, client, monkeypatch, shape, mode
):
    owner, tid, run_id, approval_ids = await _interrupted_pg_thread(db_session, monkeypatch, calls=2)
    # Match expiry state to mode so each case genuinely tests approval ID identity rejection.
    if mode == "expire":
        async with setup_and_teardown_db() as s:
            for aid in approval_ids:
                (await s.get(Approval, aid)).expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
            await s.commit()
    elif mode == "reject":
        async with setup_and_teardown_db() as s:
            (await s.get(Approval, approval_ids[0])).expires_at = datetime.now(timezone.utc) - timedelta(minutes=5)
            await s.commit()

    bad_ids = (
        [str(approval_ids[0])] if shape == "incomplete"
        else [str(approval_ids[0]), str(approval_ids[0])] if shape == "duplicate_same_len"
        else [str(approval_ids[0]), str(approval_ids[1]), str(approval_ids[0])]
    )
    audit_spy = AsyncMock()
    monkeypatch.setattr(execution, "execute_audited", audit_spy)
    headers = {"Authorization": f"Bearer {create_access_token(owner)}"}
    if mode == "expire":
        r = await client.post(
            f"/threads/{tid}/approvals/expire",
            headers=headers,
            json={"run_id": str(run_id), "approval_ids": bad_ids},
        )
    else:
        r = await client.post(
            f"/threads/{tid}/resume",
            headers=headers,
            json={"run_id": str(run_id), "approval_ids": bad_ids, "decision": mode == "approve"},
        )
    assert r.status_code == 409
    audit_spy.assert_not_awaited()
    async with setup_and_teardown_db() as s:
        for aid in approval_ids:
            row = await s.get(Approval, aid)
            assert row.status == "pending"
            assert row.decided_at is None
        assert (await s.get(Thread, tid)).status == "waiting_approval"


async def test_resume_admission_cancellation_rolls_back_and_protects_committed_claim(
    db_session, setup_and_teardown_db, monkeypatch
):
    # Case 1: Cancelled before commit (during graph.aget_state) rolls back cleanly.
    owner, tid, run_id, approval_ids = await _interrupted_pg_thread(db_session, monkeypatch)
    cp = get_checkpointer()
    await cp.setup()
    try:
        graph = compile_agent_graph(cp.saver)
        real_aget_state = graph.aget_state

        async def cancel_state(*args, **kwargs):
            raise asyncio.CancelledError()

        graph.aget_state = cancel_state
        async with setup_and_teardown_db() as s:
            with pytest.raises(asyncio.CancelledError):
                await execution.resume_thread(
                    s, thread_id=tid, user_id=owner, run_id=run_id,
                    approval_ids=approval_ids, decision=True, graph=graph,
                )
            # Session must be clean/reusable after cancellation rollback.
            assert (await s.get(Thread, tid)).status == "waiting_approval"
        async with setup_and_teardown_db() as s:
            assert (await s.get(Thread, tid)).status == "waiting_approval"
            approval = await s.get(Approval, approval_ids[0])
            assert approval.status == "pending"
            assert approval.decided_at is None
            assert approval.execution_started_at is None

        # Case 2: Cancelled right after commit() persists the claim; claim must stay protected.
        graph.aget_state = real_aget_state
        audit_spy = AsyncMock()
        monkeypatch.setattr(execution, "execute_audited", audit_spy)
        async with setup_and_teardown_db() as s:
            real_commit = s.commit

            async def commit_then_cancel():
                await real_commit()
                raise asyncio.CancelledError()

            s.commit = commit_then_cancel
            with pytest.raises(asyncio.CancelledError):
                await execution.resume_thread(
                    s, thread_id=tid, user_id=owner, run_id=run_id,
                    approval_ids=approval_ids, decision=True, graph=graph,
                )
            s.commit = real_commit

        async with setup_and_teardown_db() as s:
            assert (await s.get(Thread, tid)).status == "running"
            approval = await s.get(Approval, approval_ids[0])
            assert approval.status == "approved"
            assert approval.execution_started_at is not None
            with pytest.raises(HTTPException) as exc:
                await execution.resume_thread(
                    s, thread_id=tid, user_id=owner, run_id=run_id,
                    approval_ids=approval_ids, decision=True, graph=graph,
                )
            assert exc.value.status_code == 409
        audit_spy.assert_not_awaited()
    finally:
        await cp.close()


async def test_cleanup_timeout_bounds_rollback_and_close(db_session, client, monkeypatch):
    from app.documents.ingestion import cleanup_resource, resource_admission_blocked

    owner, tid, run_id, approval_ids = await _interrupted_pg_thread(db_session, monkeypatch)
    monkeypatch.setattr(execution, "CLEANUP_TIMEOUT_SECONDS", 0.1)

    release, finished = asyncio.Event(), asyncio.Event()

    async def hang():
        await release.wait()
        finished.set()

    # Hanging rollback during resume admission must stay bounded and preserve the error.
    async def fail_state(*args, **kwargs):
        raise asyncio.CancelledError()

    graph = SimpleNamespace(aget_state=fail_state)
    fake_session = SimpleNamespace(info={}, rollback=AsyncMock(side_effect=hang))
    monkeypatch.setattr(ThreadRepository, "lock_owned_thread", AsyncMock(return_value=SimpleNamespace(run_id=run_id, agent_id=uuid4())))
    monkeypatch.setattr(AgentRepository, "get_by_id", AsyncMock(return_value=SimpleNamespace(allowed_tools=["send_email"])))
    monkeypatch.setattr(ThreadRepository, "compare_and_set_status", AsyncMock(return_value=True))
    fake_session.refresh = AsyncMock()
    try:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(
                execution.resume_thread(
                    fake_session, thread_id=tid, user_id=owner, run_id=run_id,
                    approval_ids=approval_ids, decision=True, graph=graph,
                ),
                timeout=2,
            )
        fake_session.rollback.assert_awaited_once()
        assert resource_admission_blocked.is_set()
        assert not finished.is_set()
    finally:
        release.set()
        await asyncio.wait_for(finished.wait(), 2)

    # Isolate the second failure scenario only after the fake rollback terminates.
    resource_admission_blocked.clear()
    release, finished = asyncio.Event(), asyncio.Event()

    async def bounded_cleanup(action, resource, **kwargs):
        return await cleanup_resource(action, resource, timeout=0.1, **kwargs)

    monkeypatch.setattr(threads, "cleanup_resource", bounded_cleanup)

    # Hanging checkpointer.close() during expire endpoint cleanup must stay bounded.
    cp = SimpleNamespace(setup=AsyncMock(side_effect=TimeoutError), close=AsyncMock(side_effect=hang), saver=None)
    monkeypatch.setattr(threads, "get_checkpointer", lambda: cp)
    headers = {"Authorization": f"Bearer {create_access_token(owner)}"}
    try:
        r = await asyncio.wait_for(
            client.post(
                f"/threads/{tid}/approvals/expire",
                headers=headers,
                json={"run_id": str(run_id), "approval_ids": [str(a) for a in approval_ids]},
            ),
            timeout=2,
        )
        assert r.status_code == 504
        cp.setup.assert_awaited_once()
        cp.close.assert_awaited_once()
        assert resource_admission_blocked.is_set()
        assert not finished.is_set()
    finally:
        release.set()
        await asyncio.wait_for(finished.wait(), 2)
