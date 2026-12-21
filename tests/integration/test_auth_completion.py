from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.main import app
from app.db.models import User
from app.api.middleware import CSRF_COOKIE_NAME, CSRF_HEADER_NAME
from app.api.routes.auth import REFRESH_COOKIE_NAME


async def register_and_login(client):
    email = f"{uuid4()}@example.com"
    credentials = {
        "email": email,
        "password": "TestPassword123!",
    }

    registered = await client.post(
        "/auth/register", json=credentials
    )
    assert registered.status_code == 201

    login = await client.post(
        "/auth/login", json=credentials
    )
    assert login.status_code == 200

    headers = {
        "Authorization": f"Bearer {login.json()['access_token']}"
    }

    return email, headers


@pytest.mark.asyncio
async def test_me_requires_authentication(client):
    response = await client.get("/auth/me")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_me_returns_safe_account_information(client):
    email, headers = await register_and_login(client)

    response = await client.get(
        "/auth/me", headers=headers
    )

    assert response.status_code == 200

    data = response.json()

    assert set(data) == {
        "id",
        "email",
        "is_owner",
        "is_demo",
        "demo_expires_at",
        "can_invoke",
    }

    assert data["email"] == email
    assert data["is_owner"] is False
    assert data["is_demo"] is False
    assert data["can_invoke"] is False


@pytest.mark.asyncio
async def test_me_reflects_fresh_demo_access(client, db_session):
    email, headers = await register_and_login(client)

    user = await db_session.scalar(
        select(User).where(User.email == email)
    )

    user.is_demo = True
    user.demo_expires_at = (
        datetime.now(timezone.utc) + timedelta(hours=1)
    )

    await db_session.commit()

    response = await client.get("/auth/me", headers=headers)

    assert response.status_code == 200
    assert response.json()["can_invoke"] is True

    user.demo_expires_at = (
        datetime.now(timezone.utc) - timedelta(seconds=1)
    )

    await db_session.commit()

    response = await client.get("/auth/me", headers=headers)

    assert response.status_code == 200
    assert response.json()["can_invoke"] is False


@pytest.mark.asyncio
async def test_logout_and_cookie_security(db_session):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://test",
    ) as client:
        await register_and_login(client)

        cookies = {
            cookie.name: cookie
            for cookie in client.cookies.jar
        }

        refresh = cookies[REFRESH_COOKIE_NAME]
        csrf = cookies[CSRF_COOKIE_NAME]

        assert refresh.secure
        assert refresh.has_nonstandard_attr("HttpOnly")
        assert refresh.path == "/auth"

        assert csrf.secure
        assert not csrf.has_nonstandard_attr("HttpOnly")
        assert csrf.path == "/"

        blocked = await client.post("/auth/logout")
        assert blocked.status_code == 401

        # Rotate the refresh token before logout.
        rotated = await client.post(
            "/auth/refresh",
            headers={CSRF_HEADER_NAME: csrf.value},
        )

        assert rotated.status_code == 200

        refresh_token = client.cookies.get(
            REFRESH_COOKIE_NAME
        )
        csrf_token = client.cookies.get(CSRF_COOKIE_NAME)

        assert refresh_token != refresh.value
        assert csrf_token != csrf.value

        logged_out = await client.post(
            "/auth/logout",
            headers={CSRF_HEADER_NAME: csrf_token},
        )

        assert logged_out.status_code == 204
        assert logged_out.content == b""

        assert client.cookies.get(REFRESH_COOKIE_NAME) is None
        assert client.cookies.get(CSRF_COOKIE_NAME) is None

        # Restore revoked credentials to simulate replay.
        client.cookies.set(
            REFRESH_COOKIE_NAME,
            refresh_token,
            path="/auth",
        )
        client.cookies.set(
            CSRF_COOKIE_NAME,
            csrf_token,
            path="/",
        )

        replay = await client.post(
            "/auth/refresh",
            headers={CSRF_HEADER_NAME: csrf_token},
        )

        assert replay.status_code == 401


@pytest.mark.asyncio
async def test_concurrent_refresh_cannot_create_two_valid_tokens():
    import asyncio

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://test",
    ) as first, AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://test",
    ) as second:

        await register_and_login(first)

        refresh = first.cookies.get(REFRESH_COOKIE_NAME)
        csrf = first.cookies.get(CSRF_COOKIE_NAME)

        second.cookies.set(
            REFRESH_COOKIE_NAME, refresh, path="/auth"
        )
        second.cookies.set(
            CSRF_COOKIE_NAME, csrf, path="/"
        )

        headers = {CSRF_HEADER_NAME: csrf}

        responses = await asyncio.wait_for(
            asyncio.gather(
                first.post("/auth/refresh", headers=headers),
                second.post("/auth/refresh", headers=headers),
            ),
            timeout=10,
        )

        assert sorted(
            response.status_code for response in responses
        ) == [200, 401]

        winner = (
            first if responses[0].status_code == 200
            else second
        )

        # Reuse detection must revoke the replacement too.
        replay = await winner.post(
            "/auth/refresh",
            headers={
                CSRF_HEADER_NAME: winner.cookies.get(
                    CSRF_COOKIE_NAME
                )
            },
        )

        assert replay.status_code == 401


@pytest.mark.asyncio
async def test_concurrent_family_refresh_and_logout():
    import asyncio

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://test",
    ) as first, AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://test",
    ) as second:

        await register_and_login(first)

        old_refresh = first.cookies.get(REFRESH_COOKIE_NAME)
        old_csrf = first.cookies.get(CSRF_COOKIE_NAME)

        rotated = await first.post(
            "/auth/refresh",
            headers={CSRF_HEADER_NAME: old_csrf},
        )
        assert rotated.status_code == 200

        second.cookies.set(
            REFRESH_COOKIE_NAME, old_refresh, path="/auth"
        )
        second.cookies.set(
            CSRF_COOKIE_NAME, old_csrf, path="/"
        )

        refresh, logout = await asyncio.wait_for(
            asyncio.gather(
                first.post(
                    "/auth/refresh",
                    headers={
                        CSRF_HEADER_NAME: first.cookies.get(
                            CSRF_COOKIE_NAME
                        )
                    },
                ),
                second.post(
                    "/auth/logout",
                    headers={CSRF_HEADER_NAME: old_csrf},
                ),
            ),
            timeout=10,
        )

        assert logout.status_code == 204
        assert refresh.status_code in (200, 401)

        replay = await first.post(
            "/auth/refresh",
            headers={
                CSRF_HEADER_NAME: first.cookies.get(
                    CSRF_COOKIE_NAME
                )
            },
        )

        assert replay.status_code == 401
