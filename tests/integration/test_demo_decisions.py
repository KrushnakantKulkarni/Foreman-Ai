import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.auth.tokens import create_access_token
from app.db.models import DemoRequest, User


pytestmark = pytest.mark.asyncio


async def create_accounts(session):
    owner = User(
        email="owner@example.com",
        password_hash="unused-test-hash",
        is_owner=True,
    )

    applicant = User(
        email="applicant@example.com",
        password_hash="unused-test-hash",
    )

    session.add_all([owner, applicant])
    await session.commit()
    await session.refresh(owner)
    await session.refresh(applicant)

    return owner, applicant


def auth_headers(user):
    return {
        "Authorization": f"Bearer {create_access_token(user.id)}"
    }


async def submit_request(client, session, email):
    response = await client.post(
        "/demo-requests",
        json={
            "email": email,
            "name": "Demo Applicant",
            "reason": "Evaluate Foreman",
        },
    )

    assert response.status_code == 202

    return await session.scalar(
        select(DemoRequest).where(
            DemoRequest.email == email
        )
    )


async def test_owner_can_list_requests(client, db_session):
    owner, applicant = await create_accounts(db_session)
    record = await submit_request(
        client, db_session, applicant.email
    )

    response = await client.get(
        "/demo-requests",
        headers=auth_headers(owner),
    )

    assert response.status_code == 200
    assert len(response.json()) == 1
    assert response.json()[0]["id"] == str(record.id)
    assert response.json()[0]["status"] == "pending"
    assert "password_hash" not in response.text


@pytest.mark.parametrize("operation", ["list", "approve", "deny"])
@pytest.mark.parametrize("authenticated", [True, False])
async def test_owner_routes_reject_unauthorized(
    client, db_session, operation, authenticated
):
    owner, applicant = await create_accounts(db_session)
    record = await submit_request(
        client, db_session, applicant.email
    )

    headers = auth_headers(applicant) if authenticated else {}

    if operation == "list":
        response = await client.get(
            "/demo-requests", headers=headers
        )
    else:
        response = await client.post(
            f"/demo-requests/{record.id}/{operation}",
            headers=headers,
        )

    assert response.status_code == (403 if authenticated else 401)

    if authenticated:
        assert response.json()["code"] == "owner_required"

    await db_session.refresh(record)
    await db_session.refresh(applicant)

    assert record.status == "pending"
    assert applicant.is_demo is False
    assert applicant.demo_expires_at is None


async def test_owner_approves_demo(client, db_session):
    owner, applicant = await create_accounts(db_session)
    record = await submit_request(
        client, db_session, applicant.email
    )

    before = datetime.now(timezone.utc)

    response = await client.post(
        f"/demo-requests/{record.id}/approve",
        headers=auth_headers(owner),
    )

    after = datetime.now(timezone.utc)

    assert response.status_code == 200
    assert response.json()["status"] == "approved"

    await db_session.refresh(record)
    await db_session.refresh(applicant)

    assert record.status == "approved"
    assert record.decided_by == owner.id
    assert before <= record.decided_at <= after

    assert applicant.is_demo is True
    assert applicant.is_owner is False
    assert (
        before + timedelta(hours=24)
        <= applicant.demo_expires_at
        <= after + timedelta(hours=24)
    )


async def test_owner_denies_demo(client, db_session):
    owner, applicant = await create_accounts(db_session)
    record = await submit_request(
        client, db_session, applicant.email
    )

    response = await client.post(
        f"/demo-requests/{record.id}/deny",
        headers=auth_headers(owner),
    )

    assert response.status_code == 200
    assert response.json()["status"] == "denied"

    await db_session.refresh(record)
    await db_session.refresh(applicant)

    assert record.status == "denied"
    assert record.decided_by == owner.id
    assert record.decided_at is not None
    assert applicant.is_demo is False
    assert applicant.demo_expires_at is None


async def test_approval_requires_registered_account(
    client, db_session
):
    owner, applicant = await create_accounts(db_session)
    record = await submit_request(
        client, db_session, "unknown@example.com"
    )

    response = await client.post(
        f"/demo-requests/{record.id}/approve",
        headers=auth_headers(owner),
    )

    assert response.status_code == 409
    assert response.json()["code"] == "demo_account_not_found"

    await db_session.refresh(record)

    assert record.status == "pending"
    assert record.decided_by is None
    assert record.decided_at is None


async def test_unknown_request_returns_404(client, db_session):
    owner, applicant = await create_accounts(db_session)

    response = await client.post(
        f"/demo-requests/{uuid4()}/approve",
        headers=auth_headers(owner),
    )

    assert response.status_code == 404
    assert response.json()["code"] == "demo_request_not_found"


async def test_revoked_owner_token_is_refused(client, db_session):
    owner, applicant = await create_accounts(db_session)

    headers = auth_headers(owner)

    owner.is_owner = False
    await db_session.commit()

    response = await client.get(
        "/demo-requests", headers=headers
    )

    assert response.status_code == 403
    assert response.json()["code"] == "owner_required"


async def test_repeated_approval_cannot_extend_expiry(
    client, db_session
):
    owner, applicant = await create_accounts(db_session)
    record = await submit_request(
        client, db_session, applicant.email
    )

    url = f"/demo-requests/{record.id}/approve"
    headers = auth_headers(owner)

    first = await client.post(url, headers=headers)
    assert first.status_code == 200

    await db_session.refresh(applicant)
    original_expiry = applicant.demo_expires_at

    second = await client.post(url, headers=headers)

    assert second.status_code == 409
    assert second.json()["code"] == "demo_request_already_decided"

    await db_session.refresh(applicant)

    assert applicant.demo_expires_at == original_expiry


@pytest.mark.parametrize(
    "operations",
    [
        ("approve", "approve"),
        ("approve", "deny"),
        ("deny", "deny"),
    ],
)
async def test_concurrent_demo_decisions(
    client, db_session, operations
):
    owner, applicant = await create_accounts(db_session)

    second_owner = User(
        email="second-owner@example.com",
        password_hash="unused-test-hash",
        is_owner=True,
    )

    db_session.add(second_owner)
    await db_session.commit()
    await db_session.refresh(second_owner)

    record = await submit_request(
        client, db_session, applicant.email
    )

    responses = await asyncio.gather(
        client.post(
            f"/demo-requests/{record.id}/{operations[0]}",
            headers=auth_headers(owner),
        ),
        client.post(
            f"/demo-requests/{record.id}/{operations[1]}",
            headers=auth_headers(second_owner),
        ),
    )

    assert sorted(r.status_code for r in responses) == [200, 409]

    winner = next(r for r in responses if r.status_code == 200)
    loser = next(r for r in responses if r.status_code == 409)

    assert loser.json()["code"] == "demo_request_already_decided"

    await db_session.refresh(record)
    await db_session.refresh(applicant)

    assert record.status == winner.json()["status"]

    winner_id = (
        owner.id if responses[0].status_code == 200
        else second_owner.id
    )

    assert record.decided_by == winner_id
    assert record.decided_at is not None

    if record.status == "approved":
        assert applicant.is_demo is True
        assert applicant.demo_expires_at is not None
    else:
        assert applicant.is_demo is False
        assert applicant.demo_expires_at is None
