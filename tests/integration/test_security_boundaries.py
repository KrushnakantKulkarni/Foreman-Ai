import traceback
from datetime import datetime, timedelta, timezone
import httpx
import pytest
from jose import jwt
from uuid import uuid4
from unittest.mock import Mock

from app.api.routes import auth
from app.api.deps import get_current_user
from app.auth.sessions import create_session
from app.auth.tokens import ALGORITHM, create_access_token
from app.core.config import settings
from app.db.models import User
from app.main import app, application
import app.main as main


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


async def test_server_error_log_hides_primary_payload(monkeypatch):
    marker = "PRIVATE_PROVIDER_OR_DATABASE_ERROR"
    route = next(route for route in app.routes if getattr(route, "path", None) == "/health")

    async def fail(scope, receive, send):
        raise ValueError(marker)

    logger = Mock()
    monkeypatch.setattr(route, "app", fail)
    monkeypatch.setattr(main.structlog, "get_logger", lambda: logger)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application, raise_app_exceptions=False),
                                 base_url="http://test") as client:
        response = await client.get("/health")
    assert (response.status_code, response.json()["code"]) == (500, "internal_server_error")
    assert marker not in response.text
    logger.error.assert_called_once_with("unhandled_request_failure", error_type="ValueError",
                                         request_id=response.headers["X-Request-ID"])

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client:
        with pytest.raises(RuntimeError, match="Unhandled application request failure") as captured:
            await client.get("/health")
    assert marker not in "".join(traceback.format_exception(captured.value))


@pytest.mark.parametrize("lifetime", ["issued", "expired", "missing"])
async def test_access_token_requires_unexpired_expiration(client, db_session, monkeypatch, lifetime):
    secret = "test-only-access-token-validation"
    monkeypatch.setattr(settings, "SECRET_KEY", secret)
    user = User(email=f"{uuid4()}@example.test", password_hash="unused")
    db_session.add(user)
    await db_session.commit()
    if lifetime == "issued":
        token = create_access_token(user.id)
    else:
        claims = {"sub": str(user.id)}
        if lifetime == "expired":
            claims["exp"] = datetime.now(timezone.utc) - timedelta(minutes=1)
        token = jwt.encode(claims, secret, algorithm=ALGORITHM)
    response = await client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    if lifetime == "issued":
        assert response.status_code == 200 and response.json()["id"] == str(user.id)
    else:
        assert response.status_code == 401 and response.json()["code"] == "invalid_token"
        assert response.headers["WWW-Authenticate"] == "Bearer"
        assert token not in response.text and secret not in response.text


@pytest.mark.parametrize("offset", [-0.001, 0, 0.001])
def test_access_token_exclusive_expiry(monkeypatch, offset):
    from app.auth import tokens
    from jose import ExpiredSignatureError
    boundary = datetime(2030, 1, 1, tzinfo=timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return boundary + timedelta(seconds=offset)
    monkeypatch.setattr(tokens, "datetime", Clock)
    token = jwt.encode({"sub": str(uuid4()), "exp": int(boundary.timestamp())}, settings.SECRET_KEY, algorithm=ALGORITHM)
    if offset < 0:
        assert tokens.decode_access_token(token)["exp"] == int(boundary.timestamp())
    else:
        with pytest.raises(ExpiredSignatureError):
            tokens.decode_access_token(token)


@pytest.mark.parametrize(
    ("root_path", "path_prefix"),
    [("", ""), ("/edge", ""), ("/edge", "/edge"), ("/edge/v1", "/edge/v1")],
    ids=["ordinary", "stripped-prefix", "retained-prefix", "nested-prefix"],
)
async def test_csrf_refresh_and_logout_follow_router_scope(db_session, root_path, path_prefix):
    user = User(email=f"{uuid4()}@example.test", password_hash="unused")
    db_session.add(user)
    await db_session.flush()
    refresh_token, _ = await create_session(db_session, user_id=user.id)
    await db_session.commit()

    csrf = "test-csrf"
    mismatch = "wrong-csrf"
    transport = httpx.ASGITransport(app=application, root_path=root_path)
    async with httpx.AsyncClient(transport=transport, base_url="https://test") as client:
        refresh = f"{path_prefix}/auth/refresh"
        logout = f"{path_prefix}/auth/logout"

        # Model the cookies received by the ASGI app. Browser cookie-path
        # rewriting, when needed, belongs to the deployment ingress.
        cookie = f"refresh_token={refresh_token}; csrf_token={csrf}"
        for endpoint in (refresh, logout):
            for headers in (
                {"Cookie": cookie},
                {"Cookie": cookie, "X-CSRF-Token": mismatch},
                {"Cookie": f"refresh_token={refresh_token}", "X-CSRF-Token": csrf},
            ):
                rejected = await client.post(endpoint, headers=headers)
                body = rejected.json()
                assert rejected.status_code == body["status"] == 401
                assert body["code"] == "csrf_failed"
                assert rejected.headers["content-type"] == "application/problem+json"
                assert body["request_id"] == rejected.headers["X-Request-ID"]
                assert "set-cookie" not in rejected.headers
                assert all(value not in rejected.text for value in (refresh_token, csrf, mismatch))

        rotated = await client.post(refresh, headers={"Cookie": cookie, "X-CSRF-Token": csrf})
        assert rotated.status_code == 200
        assert rotated.json()["expires_in"] == 900
        new_refresh = rotated.cookies["refresh_token"]
        new_csrf = rotated.cookies["csrf_token"]
        assert new_refresh != refresh_token and new_csrf != csrf

        updated_cookie = f"refresh_token={new_refresh}; csrf_token={new_csrf}"
        updated_headers = {"Cookie": updated_cookie, "X-CSRF-Token": new_csrf}
        logged_out = await client.post(logout, headers=updated_headers)
        assert logged_out.status_code == 204 and not logged_out.content
        expired_cookies = logged_out.headers.get_list("set-cookie")
        assert any(header.startswith("refresh_token=") and "Max-Age=0" in header for header in expired_cookies)
        assert any(header.startswith("csrf_token=") and "Max-Age=0" in header for header in expired_cookies)

        after_logout = await client.post(refresh, headers=updated_headers)
        assert (after_logout.status_code, after_logout.json()["code"]) == (401, "invalid_credentials")
        assert new_refresh not in after_logout.text and new_csrf not in after_logout.text


async def test_csrf_refresh_redirect_and_root_path_boundary():
    transport = httpx.ASGITransport(app=application, root_path="/edge")
    async with httpx.AsyncClient(transport=transport, base_url="https://test") as client:
        redirected = await client.post("/edge/auth/refresh/", follow_redirects=True)
        assert [response.status_code for response in redirected.history] == [307]
        assert redirected.request.url.path == "/edge/auth/refresh"
        assert (redirected.status_code, redirected.json()["code"]) == (401, "csrf_failed")

        unaffected = await client.get("/edge/health")
        assert unaffected.status_code == 200 and unaffected.json() == {"status": "ok"}
        outside_scope = await client.post("/edger/auth/refresh")
        assert (outside_scope.status_code, outside_scope.json()["code"]) == (404, "http_404")


@pytest.mark.parametrize("case", ["unsigned", "HS512", "missing", "empty", "non-string", "non-uuid"])
async def test_reject_invalid_bearer(client, db_session, case):
    user = User(email=f"{uuid4()}@example.test", password_hash="unused")
    db_session.add(user)
    await db_session.commit()
    claims = {"sub": str(user.id), "exp": datetime.now(timezone.utc) + timedelta(minutes=2)}
    if case == "missing":
        del claims["sub"]
    elif case in {"empty", "non-string", "non-uuid"}:
        claims["sub"] = {"empty": "", "non-string": 42, "non-uuid": "bad"}[case]
    algorithm = "HS512" if case == "HS512" else ALGORITHM
    token = jwt.encode(claims, settings.SECRET_KEY, algorithm=algorithm)
    if case == "unsigned":
        token = "eyJhbGciOiJub25lIn0." + token.split(".")[1] + "."
    response = await client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_token"
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert token not in response.text
