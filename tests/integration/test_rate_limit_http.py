from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.api.deps import get_current_user
from app.api.routes import auth, threads
from app.core.redis_client import RedisUnavailable
from app.main import app


@pytest.mark.parametrize(
    "operation,limit",
    [
        ("login", 5),
        ("register", 3),
        ("invoke", 10),
    ],
)
@pytest.mark.parametrize("redis_down", [False, True])
async def test_protected_endpoint_admission(
    client,
    monkeypatch,
    mock_redis_admission,
    operation,
    limit,
    redis_down,
):
    if redis_down:
        mock_redis_admission.side_effect = RedisUnavailable(
            "PRIVATE_REDIS_ERROR"
        )
        expected_status = 503
        expected_code = "limiter_unavailable"
    else:
        mock_redis_admission.side_effect = None
        mock_redis_admission.return_value = [limit + 1, 45]
        expected_status = 429
        expected_code = "rate_limit_exceeded"

    password_check = AsyncMock()
    password_hash = AsyncMock()
    thread_lookup = AsyncMock()
    user_lookup = AsyncMock()

    monkeypatch.setattr(
        auth, "verify_password", password_check
    )
    monkeypatch.setattr(
        auth, "get_password_hash", password_hash
    )
    monkeypatch.setattr(
        auth.user_repo, "get_user_by_email", user_lookup
    )
    monkeypatch.setattr(
        threads.thread_repo, "get_by_id", thread_lookup
    )

    if operation == "invoke":
        user_id = uuid4()

        app.dependency_overrides[get_current_user] = (
            lambda: user_id
        )

        path = f"/threads/{uuid4()}/invoke"
        payload = {"message": "Test request"}
    else:
        path = f"/auth/{operation}"
        payload = {
            "email": "limiter@example.com",
            "password": "test-password-123",
        }

    try:
        response = await client.post(path, json=payload)
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == expected_status
    assert response.json()["code"] == expected_code
    assert "PRIVATE_REDIS_ERROR" not in response.text

    if not redis_down:
        assert response.headers["Retry-After"] == "45"

    mock_redis_admission.assert_awaited_once()

    password_check.assert_not_called()
    password_hash.assert_not_called()
    user_lookup.assert_not_called()
    thread_lookup.assert_not_called()
