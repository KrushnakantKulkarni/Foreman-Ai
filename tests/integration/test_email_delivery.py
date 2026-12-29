import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, update

from app.agents import execution
from app.agents.graph import compile_agent_graph
from app.auth.tokens import create_access_token
from app.checkpointer.postgres_saver import setup_checkpointer
from app.core import email_delivery
from app.core.config import settings
from app.db.models import Agent, Approval, EmailDeliveryReservation, FeatureFlag, Thread, User
from app.llm.models import LLMResponse, ToolCall, Usage
from app.tools.email_tool import MailgunResult

LEDGER = EmailDeliveryReservation


@pytest.fixture
def real_email(monkeypatch):
    monkeypatch.setattr(settings, "email_delivery_mode", "real")
    monkeypatch.setattr(settings, "email_recipient_allowlist", [])
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    # The integration fixture owns its schema. The separately migrated role
    # regression exercises the real privilege gate with a restricted role.
    monkeypatch.setattr(email_delivery, "require_safe_email_db_role", AsyncMock())
    transport = AsyncMock(return_value=MailgunResult("provider_accepted", "<example@provider>"))
    monkeypatch.setattr(email_delivery, "send_mailgun_email", transport)
    return transport


async def create_user(factory):
    email = f"{uuid4().hex}@example.com"
    settings.email_recipient_allowlist.append(email)
    async with factory.begin() as session:
        user = User(
            email=email, password_hash="test-only",
            is_demo=True, demo_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        session.add(user)
        await session.flush()
        assert await email_delivery.verify_mailbox(session, user.id, email)
        return user.id, email


def proposal(email):
    return {"to": email, "subject": "Controlled demo", "body": "Plain-text demo"}


async def propose(factory, user_id, arguments):
    async with factory.begin() as session:
        agent = Agent(user_id=user_id, name="Email demo", instructions="Test", allowed_tools=["send_email"])
        session.add(agent)
        await session.flush()
        thread = Thread(user_id=user_id, agent_id=agent.id, status="idle")
        session.add(thread)
        await session.flush()
        thread_id = thread.id

    gateway = AsyncMock()
    gateway.chat.return_value = LLMResponse(
        content="Approval required", model="test",
        usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        tool_calls=[ToolCall(id="mail", name="send_email", arguments=arguments)],
    )
    checkpointer = await setup_checkpointer()
    try:
        graph = compile_agent_graph(checkpointer.saver, gateway=gateway, model="test")
        async with factory() as session:
            pending = await execution.invoke_thread(
                session, thread_id=thread_id, user_id=user_id, message="Propose an email", graph=graph,
            )
        return thread_id, {key: pending[key] for key in ("run_id", "approval_ids")}
    finally:
        await checkpointer.close()


def headers(user_id):
    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


@pytest.mark.parametrize(
    ("decision", "provider_outcome", "response_code", "delivery_outcome"),
    [
        (True, "provider_accepted", 200, "provider_accepted"),
        (True, "rejected", 200, "rejected"),
        (True, "uncertain", 502, "uncertain"),
        (False, "provider_accepted", 200, "rejected"),
    ],
)
async def test_email_approval_contract_and_replay(
    client, setup_and_teardown_db, real_email, decision, provider_outcome, response_code, delivery_outcome,
):
    factory = setup_and_teardown_db
    user_id, email = await create_user(factory)
    thread, request = await propose(factory, user_id, proposal(email))
    real_email.assert_not_called()
    path = f"/threads/{thread}"
    auth = headers(user_id)
    pending = (await client.get(f"{path}/approvals", headers=auth)).json()["approvals"][0]
    assert pending["delivery_mode"] == "real" and pending["delivery_outcome"] is None
    assert pending["arguments"] == proposal(email)
    payload = request | {"decision": decision}
    real_email.return_value = MailgunResult(
        provider_outcome, "<example@provider>" if provider_outcome == "provider_accepted" else None,
    )

    first = await client.post(f"{path}/resume", headers=auth | {"Idempotency-Key": "email-test-replay"}, json=payload)
    assert first.status_code == response_code, first.text
    if response_code == 200:
        assert first.json()["email_deliveries"] == [{
            "approval_id": request["approval_ids"][0],
            "delivery_mode": "real", "delivery_outcome": delivery_outcome,
        }]
    else:
        assert first.json()["code"] == "email_delivery_uncertain"
    receipt = (await client.get(f"{path}/approvals", headers=auth)).json()["approvals"][0]
    assert receipt["delivery_outcome"] == delivery_outcome
    assert "example@provider" not in first.text + str(receipt)

    replay = await client.post(f"{path}/resume", headers=auth | {"Idempotency-Key": "email-test-replay"}, json=payload)
    if response_code == 200:
        assert replay.json() == first.json()
    else:
        assert replay.status_code == 409
        assert replay.json()["code"] == "idempotency_outcome_unknown"
    other_key = await client.post(f"{path}/resume", headers=auth | {"Idempotency-Key": "email-other-key"}, json=payload)
    assert other_key.status_code == 409
    if decision:
        real_email.assert_awaited_once_with(**proposal(email))
        other_thread, other_request = await propose(factory, user_id, proposal(email))
        other = await client.post(
            f"/threads/{other_thread}/resume", headers=auth, json=other_request | {"decision": True},
        )
        assert other.status_code == 409 and other.json()["code"] == "email_user_quota_exhausted"
        real_email.assert_awaited_once()
    else:
        real_email.assert_not_called()


@pytest.mark.parametrize(
    ("case", "code"),
    [
        ("owner_only", "email_demo_required"),
        ("ordinary", "demo_required"),
        ("expired", "demo_expired"),
        ("unverified", "email_recipient_not_authorized"),
        ("changed", "email_recipient_not_authorized"),
        ("not_allowlisted", "email_recipient_not_authorized"),
        ("wrong_recipient", "email_recipient_not_authorized"),
        ("disabled", "email_delivery_disabled"),
        ("kill_switch", "invokes_disabled"),
    ],
)
async def test_policy_refuses_without_claiming_or_dispatching(
    client, setup_and_teardown_db, real_email, monkeypatch, case, code,
):
    factory = setup_and_teardown_db
    user_id, email = await create_user(factory)
    recipient = "somebody-else@example.com" if case == "wrong_recipient" else email
    thread, request = await propose(factory, user_id, proposal(recipient))
    async with factory.begin() as session:
        user = await session.get(User, user_id)
        if case in ("ordinary", "owner_only"):
            user.is_demo = False
            user.is_owner = case == "owner_only"
        elif case == "expired":
            user.demo_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        elif case in ("unverified", "changed"):
            user.verified_email = None
            user.email_verified_at = None
            if case == "changed":
                user.email = "changed@example.com"
        elif case == "not_allowlisted":
            settings.email_recipient_allowlist.clear()
        elif case == "disabled":
            monkeypatch.setattr(settings, "email_delivery_mode", "simulated")
        elif case == "kill_switch":
            (await session.get(FeatureFlag, "INVOKES_ENABLED")).enabled = False

    response = await client.post(
        f"/threads/{thread}/resume", headers=headers(user_id), json=request | {"decision": True},
    )
    assert response.status_code == (503 if case in ("disabled", "kill_switch") else 403)
    assert response.json()["code"] == code
    async with factory() as session:
        approval = await session.get(Approval, UUID(request["approval_ids"][0]))
        assert (approval.status, approval.execution_started_at) == ("pending", None)
        assert await session.scalar(select(func.count()).select_from(LEDGER)) == 0
    real_email.assert_not_called()


async def test_legacy_proposal_stays_mock(client, setup_and_teardown_db, real_email, monkeypatch):
    factory = setup_and_teardown_db
    user_id, email = await create_user(factory)
    monkeypatch.setattr(settings, "email_delivery_mode", "simulated")
    thread, request = await propose(factory, user_id, proposal(email))
    async with factory.begin() as session:
        approval = await session.get(Approval, UUID(request["approval_ids"][0]))
        approval.delivery_mode = None
    monkeypatch.setattr(settings, "email_delivery_mode", "real")
    response = await client.post(
        f"/threads/{thread}/resume", headers=headers(user_id), json=request | {"decision": True},
    )
    assert response.status_code == 200
    assert response.json()["email_deliveries"][0]["delivery_outcome"] == "simulated"
    real_email.assert_not_called()


async def test_concurrent_quota_and_day_rollover(setup_and_teardown_db, real_email):
    factory = setup_and_teardown_db
    users = [await create_user(factory) for _ in range(5)]

    async def attempt(user):
        async with factory.begin() as session:
            try:
                await email_delivery.reserve_email(
                    session, user_id=user[0], approval_id=uuid4(), run_id=uuid4(), arguments=proposal(user[1]),
                )
            except HTTPException as exc:
                return exc.detail["code"]
            return "admitted"

    same_user = await asyncio.gather(*(attempt(users[0]) for _ in range(2)))
    assert sorted(same_user) == ["admitted", "email_user_quota_exhausted"]
    final_slots = await asyncio.gather(*(attempt(user) for user in users[1:]))
    assert sorted(final_slots) == ["admitted"] * 2 + ["email_daily_quota_exhausted"] * 2

    async with factory.begin() as session:
        await session.execute(update(LEDGER).values(admission_date=LEDGER.admission_date - 1))
    assert await attempt(users[0]) == "email_user_quota_exhausted"
    assert await attempt(users[1 + final_slots.index("email_daily_quota_exhausted")]) == "admitted"
    real_email.assert_not_called()


async def test_provider_acceptance_survives_audit_failure(
    client, setup_and_teardown_db, real_email, monkeypatch,
):
    factory = setup_and_teardown_db
    user_id, email = await create_user(factory)
    thread, request = await propose(factory, user_id, proposal(email))

    async def failing_audit(*, handler, arguments, **_):
        assert await handler(**arguments) == {"status": "provider_accepted"}
        raise RuntimeError("audit storage unavailable")

    monkeypatch.setattr(execution, "execute_audited", failing_audit)
    with pytest.raises(RuntimeError, match="audit storage unavailable"):
        await client.post(
            f"/threads/{thread}/resume", headers=headers(user_id), json=request | {"decision": True},
        )
    async with factory() as session:
        row = (await session.scalars(select(LEDGER))).one()
        assert row.provider_message_id == "<example@provider>" and row.outcome == "provider_accepted"
        assert (await session.get(Thread, thread)).execution_outcome == "failed"
        assert (await session.get(Approval, row.approval_id)).executed_at is None
    receipt = (await client.get(f"/threads/{thread}/approvals", headers=headers(user_id))).json()["approvals"][0]
    assert receipt["delivery_outcome"] == "provider_accepted"
    real_email.assert_awaited_once()


async def test_dispatch_claim_survives_cancellation(setup_and_teardown_db, real_email):
    factory = setup_and_teardown_db
    user_id, email = await create_user(factory)
    async with factory.begin() as session:
        reservation_id = await email_delivery.reserve_email(
            session, user_id=user_id, approval_id=uuid4(), run_id=uuid4(), arguments=proposal(email),
        )

    called = asyncio.Event()

    async def wait_for_cancel(**_):
        called.set()
        await asyncio.Event().wait()

    real_email.side_effect = wait_for_cancel
    args = dict(reservation_id=reservation_id, user_id=user_id, **proposal(email))
    task = asyncio.create_task(email_delivery.deliver_reserved_email(**args))
    try:
        await asyncio.wait_for(called.wait(), 5)
        with pytest.raises(HTTPException) as duplicate:
            await email_delivery.deliver_reserved_email(**args)
        assert duplicate.value.detail["code"] == "email_delivery_uncertain"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    async with factory() as session:
        row = await session.get(LEDGER, reservation_id)
        assert row.outcome == "uncertain" and row.dispatch_started_at is not None
        assert row.settled_at is None
    real_email.assert_awaited_once()


@pytest.mark.parametrize("field,value", [
    ("to", "one@example.com,two@example.com"),
    ("subject", "x" * 201),
    ("subject", "Header\r\nBCC:"),
    ("body", "x" * 4001),
    ("bcc", "one@example.com"),
])
def test_real_payload_validation(field, value):
    with pytest.raises(HTTPException) as invalid:
        email_delivery.validate_real_email(proposal("one@example.com") | {field: value})
    assert invalid.value.detail["code"] == "email_invalid_payload"


@pytest.mark.parametrize("change", ["demo_expired", "verification_removed", "kill_switch"])
async def test_known_post_admission_rejection_finishes_without_dispatch(
    client, setup_and_teardown_db, real_email, monkeypatch, change,
):
    factory = setup_and_teardown_db
    user_id, mailbox = await create_user(factory)
    thread, request = await propose(factory, user_id, proposal(mailbox))
    original = email_delivery.deliver_reserved_email

    async def change_policy_before_dispatch(**kwargs):
        async with factory.begin() as session:
            reserved = await session.get(LEDGER, kwargs["reservation_id"])
            assert reserved.outcome == "uncertain" and reserved.dispatch_started_at is None
            user = await session.get(User, user_id)
            if change == "demo_expired":
                user.demo_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            elif change == "verification_removed":
                user.verified_email = None
                user.email_verified_at = None
            else:
                (await session.get(FeatureFlag, "INVOKES_ENABLED")).enabled = False
        return await original(**kwargs)

    monkeypatch.setattr(execution, "deliver_reserved_email", change_policy_before_dispatch)
    auth = headers(user_id) | {"Idempotency-Key": "late-rejection"}
    response = await client.post(f"/threads/{thread}/resume", headers=auth, json=request | {"decision": True})
    assert response.status_code == 200, response.text
    assert response.json()["email_deliveries"] == [{
        "approval_id": request["approval_ids"][0], "delivery_mode": "real", "delivery_outcome": "rejected",
    }]
    receipt = (await client.get(f"/threads/{thread}/approvals", headers=headers(user_id))).json()
    assert receipt["status"] == "idle" and not receipt["actionable"]
    approval = receipt["approvals"][0]
    assert approval["status"] == "approved" and approval["executed_at"] is not None
    assert approval["delivery_outcome"] == "rejected"
    async with factory.begin() as session:
        reservation = (await session.scalars(select(LEDGER))).one()
        assert reservation.outcome == "rejected" and reservation.settled_at is not None
        assert reservation.dispatch_started_at is None
        persisted = await session.get(Thread, thread)
        assert (persisted.status, persisted.execution_outcome) == ("idle", "completed")

        user = await session.get(User, user_id)
        user.demo_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
        (await session.get(FeatureFlag, "INVOKES_ENABLED")).enabled = True
        assert await email_delivery.verify_mailbox(session, user_id, mailbox)

    replay = await client.post(f"/threads/{thread}/resume", headers=auth, json=request | {"decision": True})
    assert replay.status_code == 200 and replay.json() == response.json()
    other_thread, other = await propose(factory, user_id, proposal(mailbox))
    denied = await client.post(
        f"/threads/{other_thread}/resume", headers=headers(user_id), json=other | {"decision": True},
    )
    assert denied.status_code == 409 and denied.json()["code"] == "email_user_quota_exhausted"
    real_email.assert_not_called()
