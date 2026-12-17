import pytest
from httpx import AsyncClient
from sqlalchemy import select
from app.db.models import User

@pytest.mark.integration
async def test_register_success_and_hash(client: AsyncClient, db_session):
    """Proves: Password is never stored in plain text."""
    payload = {"email": "newuser@example.com", "password": "supersecurepassword123"}
    response = await client.post("/auth/register", json=payload)
    
    assert response.status_code == 201
    
    # Verify password is hashed in DB
    result = await db_session.execute(select(User).where(User.email == "newuser@example.com"))
    user = result.scalar_one()
    assert user.password_hash != "supersecurepassword123"
    assert user.password_hash.startswith("$2b$")

@pytest.mark.integration
async def test_register_duplicate_yields_409(client: AsyncClient):
    """Proves: Duplicate registration returns 409 with structured error code."""
    payload = {"email": "dup@example.com", "password": "supersecurepassword123"}
    await client.post("/auth/register", json=payload)
    
    response = await client.post("/auth/register", json=payload)
    assert response.status_code == 409
    assert response.json() == {"code": "email_already_exists"}

@pytest.mark.integration
@pytest.mark.parametrize("password, expected_status", [
    ("short", 422),
    ("a" * 11, 422),
    ("a" * 12, 201),
])
async def test_register_password_length(
    client: AsyncClient, db_session, password, expected_status
):
    email = "weak@example.com"
    response = await client.post(
        "/auth/register",
        json={"email": email, "password": password},
    )

    assert response.status_code == expected_status

    result = await db_session.execute(
        select(User).where(User.email == email)
    )
    user = result.scalar_one_or_none()

    assert (user is not None) == (expected_status == 201)


@pytest.mark.asyncio
async def test_register_validation_does_not_expose_password(client):
    password = "Secret123"

    response = await client.post(
        "/auth/register",
        json={
            "email": "security@example.com",
            "password": password,
        },
    )

    assert response.status_code == 422
    assert password not in response.text