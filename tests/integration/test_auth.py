import pytest
from datetime import datetime, timezone
from httpx import AsyncClient, ASGITransport
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete

from app.main import app
from app.db.session import get_session, AsyncSessionLocal
from app.db.models import AuthSession, User

def _parse_cookies(response) -> dict:
    """Parse Set-Cookie headers into a name -> value dict."""
    cookies = {}
    for header in response.headers.get_list("set-cookie"):
        # Simple parsing: extract cookie name and value
        if "=" in header:
            name, value = header.split("=", 1)
            cookies[name.strip()] = value.split(";")[0].strip()
    return cookies
# ─────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────

@pytest.fixture
async def db_session():
    """Yields a real async DB session and rolls back after the test."""
    async with AsyncSessionLocal() as session:
        yield session
        await session.rollback()

@pytest.fixture
async def client(db_session: AsyncSession):
    """Overrides the FastAPI dependency to use our test DB session."""
    async def override_get_session():
        yield db_session
    
    app.dependency_overrides[get_session] = override_get_session
    
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
        
    app.dependency_overrides.clear()

@pytest.fixture
async def valid_user(client: AsyncClient, db_session: AsyncSession):
    """Creates a user via the actual /auth/register endpoint."""
    email = "auth.tester@example.com"
    password = "CorrectHorseBatteryStaple1!"

    response = await client.post("/auth/register", json={"email": email, "password": password})
    
    # DEBUG: Print the response so we can see if it's failing
    print(f"\n\n--- REGISTER RESPONSE: {response.status_code} ---")
    print(response.text)
    print("--- END REGISTER RESPONSE ---\n\n")

    result = await db_session.execute(select(User).where(User.email == email))
    user = result.scalar_one()

    yield {"email": email, "password": password, "id": user.id}

    # Cleanup
    await db_session.execute(delete(AuthSession).where(AuthSession.user_id == user.id))
    await db_session.execute(delete(User).where(User.id == user.id))
    await db_session.commit()

# ─────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────

def _assert_cookie_attributes(
    set_cookie_headers: list[str],
    cookie_name: str,
    *,
    httponly: bool,
    secure: bool = True,
    samesite: str = "Lax",
    path: str | None = None,
):
    header = next((h for h in set_cookie_headers if h.startswith(f"{cookie_name}=")), None)
    assert header is not None, f"Cookie {cookie_name} not found in Set-Cookie headers"
    
    header_lower = header.lower()
    assert ("httponly" in header_lower) == httponly
    assert ("secure" in header_lower) == secure
    assert f"samesite={samesite.lower()}" in header_lower
    if path:
        assert f"path={path}" in header_lower


# ─────────────────────────────────────────────────────────────
# Tests
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_01_successful_login(client: AsyncClient, valid_user: dict):
    response = await client.post(
        "/auth/login",
        json={"email": valid_user["email"], "password": valid_user["password"]},
    )
    assert response.status_code == 200
    
    body = response.json()
    assert "access_token" in body
    assert body["token_type"].lower() == "bearer"
    assert body["expires_in"] == 900

    headers = response.headers.get_list("set-cookie")
    _assert_cookie_attributes(headers, "refresh_token", httponly=True, secure=True, samesite="Lax", path="/auth")
    _assert_cookie_attributes(headers, "csrf_token", httponly=False, secure=True, samesite="Lax")

@pytest.mark.asyncio
async def test_02_and_03_no_enumeration(client: AsyncClient, valid_user: dict):
    wrong_pw = await client.post("/auth/login", json={"email": valid_user["email"], "password": "Wrong!"})
    missing = await client.post("/auth/login", json={"email": "missing@example.com", "password": "Wrong!"})

    assert wrong_pw.status_code == 401
    assert missing.status_code == 401
    wrong_body = wrong_pw.json()
    missing_body = missing.json()

    assert wrong_pw.status_code == missing.status_code == 401

    for response, body in (
        (wrong_pw, wrong_body),
        (missing, missing_body),
    ):
        assert body["code"] == "invalid_credentials"
        assert body["status"] == 401
        assert body["type"] == "about:blank"
        assert body["request_id"] == response.headers["X-Request-ID"]
        assert body["instance"] == f"urn:uuid:{body['request_id']}"

    assert wrong_body["request_id"] != missing_body["request_id"]

    correlation_fields = {"request_id", "instance"}

    assert {
        k: v for k, v in wrong_body.items()
        if k not in correlation_fields
    } == {
        k: v for k, v in missing_body.items()
        if k not in correlation_fields
    }

@pytest.mark.asyncio
async def test_04_lockout_after_five_failures(client: AsyncClient, valid_user: dict):
    for _ in range(5):
        r = await client.post("/auth/login", json={"email": valid_user["email"], "password": "Wrong!"})
        assert r.status_code == 401

    response = await client.post("/auth/login", json={"email": valid_user["email"], "password": "Wrong!"})
    assert response.status_code == 401
    assert response.json()["code"] == "account_locked"
    assert int(response.headers.get("Retry-After", "0")) > 0

@pytest.mark.asyncio
async def test_05_successful_refresh(client: AsyncClient, valid_user: dict):
    login = await client.post("/auth/login", json={"email": valid_user["email"], "password": valid_user["password"]})
    cookies = login.cookies
    csrf = cookies.get("csrf_token")
    refresh_token = cookies.get("refresh_token")

    refresh1 = await client.post(
        "/auth/refresh",
        cookies={"refresh_token": cookies.get("refresh_token"), "csrf_token": csrf},
        headers={"X-CSRF-Token": csrf},
    )
    assert refresh1.status_code == 200

    body = refresh1.json()
    assert "access_token" in body
    assert isinstance(body["access_token"], str) and len(body["access_token"]) > 20

    new_cookies = _parse_cookies(refresh1)
    assert "refresh_token" in new_cookies
    new_refresh = new_cookies["refresh_token"]
    assert new_refresh != refresh_token  # rotate  # rotated

    # Old refresh token must now be invalid
    reuse = await client.post(
        "/auth/refresh",
        cookies={"refresh_token": refresh_token, "csrf_token": csrf},
        headers={"X-CSRF-Token": csrf},
    )
    assert reuse.status_code == 401

@pytest.mark.asyncio
async def test_06_refresh_reuse_detection(client: AsyncClient, valid_user: dict, db_session: AsyncSession):
    login = await client.post("/auth/login", json={"email": valid_user["email"], "password": valid_user["password"]})
    original_refresh = login.cookies.get("refresh_token")
    csrf = login.cookies.get("csrf_token")

    # Rotate once
        # Rotate once
    await client.post(
        "/auth/refresh",
        cookies={"refresh_token": original_refresh, "csrf_token": csrf},
        headers={"X-CSRF-Token": csrf},
    )

    # Re-use the old token -> should trigger family revocation
    reuse = await client.post(
        "/auth/refresh",
        cookies={"refresh_token": original_refresh, "csrf_token": csrf},
        headers={"X-CSRF-Token": csrf},
    )
    assert reuse.status_code == 401

@pytest.mark.asyncio
async def test_07_missing_csrf_on_refresh(client: AsyncClient, valid_user: dict):
    login = await client.post("/auth/login", json={"email": valid_user["email"], "password": valid_user["password"]})
    
    response = await client.post(
        "/auth/refresh",
        cookies={"refresh_token": login.cookies.get("refresh_token")},
        # Intentionally omitting X-CSRF-Token header
    )
    assert response.status_code == 401
    assert response.json()["code"] == "csrf_failed"