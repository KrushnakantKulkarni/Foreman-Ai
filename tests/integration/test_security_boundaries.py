import pytest
from uuid import uuid4
from unittest.mock import Mock

from app.api.routes import auth
from app.api.deps import get_current_user
from app.main import app


@pytest.mark.parametrize("endpoint", ["login", "register"])
@pytest.mark.parametrize(
    "password",
    ["a" * 73, "\u00e9" * 37],
)
async def test_password_byte_limit(
    client, monkeypatch, endpoint, password
):
    verify = Mock()
    hash_password = Mock()

    monkeypatch.setattr(auth, "verify_password", verify)
    monkeypatch.setattr(auth, "get_password_hash", hash_password)

    response = await client.post(
        f"/auth/{endpoint}",
        json={
            "email": "boundary@example.com",
            "password": password,
        },
    )

    assert response.status_code == 422
    assert response.json()["code"] == "validation_error"
    assert password not in response.text

    verify.assert_not_called()
    hash_password.assert_not_called()


async def test_extra_field_not_disclosed(client):
    marker = "PRIVATE_FIELD_SHOULD_NOT_LEAK"

    app.dependency_overrides[get_current_user] = uuid4

    try:
        response = await client.post(
            f"/threads/{uuid4()}/invoke",
            json={
                "message": "Test",
                marker: "private value",
            },
        )

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"
        assert marker not in response.text
        assert "private value" not in response.text

    finally:
        app.dependency_overrides.pop(get_current_user, None)


async def test_approval_count_boundary(client):
    app.dependency_overrides[get_current_user] = uuid4

    try:
        response = await client.post(
            f"/threads/{uuid4()}/resume",
            json={
                "run_id": str(uuid4()),
                "approval_ids": [
                    str(uuid4()) for _ in range(11)
                ],
                "decision": True,
            },
        )

        assert response.status_code == 422
        assert response.json()["code"] == "validation_error"

    finally:
        app.dependency_overrides.pop(get_current_user, None)
