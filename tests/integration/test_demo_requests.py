import asyncio

import pytest
from sqlalchemy import func, select

from app.core.redis_client import RedisUnavailable
from app.db.models import DemoRequest


pytestmark = pytest.mark.asyncio

PAYLOAD = {
    "email": "applicant@example.com",
    "name": "Demo Applicant",
    "reason": "Evaluate Foreman",
}


async def request_count(session):
    return await session.scalar(
        select(func.count()).select_from(DemoRequest)
    )


async def test_public_demo_request(client, db_session):
    response = await client.post(
        "/demo-requests", json=PAYLOAD
    )

    assert response.status_code == 202
    assert response.json() == {"status": "accepted"}

    record = await db_session.scalar(select(DemoRequest))

    assert record.email == PAYLOAD["email"]
    assert record.name == PAYLOAD["name"]
    assert record.reason == PAYLOAD["reason"]
    assert record.status == "pending"
    assert record.decided_at is None
    assert record.decided_by is None


async def test_duplicate_demo_request(client, db_session):
    first = await client.post(
        "/demo-requests", json=PAYLOAD
    )

    second = await client.post(
        "/demo-requests", json=PAYLOAD
    )

    assert first.status_code == second.status_code == 202
    assert first.json() == second.json()
    assert await request_count(db_session) == 1


async def test_concurrent_demo_requests(client, db_session):
    responses = await asyncio.gather(
        *[
            client.post("/demo-requests", json=PAYLOAD)
            for _ in range(5)
        ]
    )

    assert all(r.status_code == 202 for r in responses)
    assert await request_count(db_session) == 1


async def test_demo_request_rate_limit(
    client, db_session, mock_redis_admission
):
    mock_redis_admission.side_effect = None
    mock_redis_admission.return_value = [4, 45]

    response = await client.post(
        "/demo-requests", json=PAYLOAD
    )

    assert response.status_code == 429
    assert response.json()["code"] == "rate_limit_exceeded"
    assert response.headers["Retry-After"] == "45"
    assert await request_count(db_session) == 0

    args = mock_redis_admission.await_args.args

    assert ":limit:demo-request:" in args[3]


async def test_demo_request_redis_failure(
    client, db_session, mock_redis_admission
):
    mock_redis_admission.side_effect = RedisUnavailable(
        "PRIVATE_REDIS_FAILURE"
    )

    response = await client.post(
        "/demo-requests", json=PAYLOAD
    )

    assert response.status_code == 503
    assert response.json()["code"] == "limiter_unavailable"
    assert "PRIVATE_REDIS_FAILURE" not in response.text
    assert await request_count(db_session) == 0


@pytest.mark.parametrize(
    "invalid_fields",
    [
        {"email": "invalid-email"},
        {"name": " "},
        {"name": "x" * 101},
        {"reason": ""},
        {"reason": "x" * 1001},
        {"is_owner": True},
        {"is_demo": True},
        {"status": "approved"},
        {"demo_expires_at": "2099-01-01T00:00:00Z"},
    ],
)
async def test_invalid_demo_request(
    client, db_session, invalid_fields
):
    response = await client.post(
        "/demo-requests",
        json={**PAYLOAD, **invalid_fields},
    )

    assert response.status_code == 422
    assert await request_count(db_session) == 0
