import json
import socket
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from app.api.routes import demo_intake, demo_requests
from app.agents import execution
from app.core import budget, demo_intake as admission, email_delivery, redis_client, rate_limiter
from app.core.config import settings
from app.db import demo_repository
from app.db.session import get_session
from app.main import app
from app.tools import email_tool


PATH = "/internal/demo-requests/intake"
SECRET = "synthetic-relay-test-only-" + "a" * 40
HEADERS = {"X-Foreman-Demo-Relay-Secret": SECRET, "X-Foreman-Demo-Client-IP": "192.0.2.1"}
PAYLOAD = {"name": "Applicant", "email": "applicant@example.com", "reason": "Evaluate"}


@pytest.fixture
def boundary(monkeypatch):
    monkeypatch.setattr(settings, "demo_intake_enabled", True)
    monkeypatch.setattr(settings, "demo_intake_relay_secret", SecretStr(SECRET))
    forbidden = Mock(side_effect=AssertionError("Intake attempted external work"))
    for module, name in ((redis_client, "redis_command"), (rate_limiter, "redis_command"),
                         (rate_limiter, "enforce_rate_limit"), (demo_repository, "create_demo_request"),
                         (demo_requests, "create_demo_request"), (email_delivery, "reserve_email"),
                         (email_tool, "send_email"), (email_tool, "send_mailgun_email"),
                         (execution, "execute_audited"),
                         (budget, "reserve"), (AsyncSession, "add"),
                         (AsyncSession, "execute"), (AsyncSession, "commit")):
        monkeypatch.setattr(module, name, forbidden)
    command = AsyncMock(return_value=[1, 0])
    repository = AsyncMock(return_value=None)
    monkeypatch.setattr(admission, "redis_command", command)
    monkeypatch.setattr(demo_intake, "create_demo_request", repository)
    async def isolated_session():
        yield object()
    monkeypatch.setitem(app.dependency_overrides, get_session, isolated_session)
    yield forbidden
    forbidden.assert_not_called()


@pytest.fixture
async def relay_client(boundary, monkeypatch):
    # Install after the event loop creates its Windows loopback wakeup socket.
    monkeypatch.setattr(socket.socket, "connect", boundary)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


def check(response, status):
    assert response.status_code == status
    if status == 202:
        assert response.json() == {"status": "accepted"}
    else:
        assert "accepted" not in response.text
        admission.redis_command.assert_not_awaited()
        demo_intake.create_demo_request.assert_not_awaited()
    for private in (SECRET, PAYLOAD["email"], PAYLOAD["reason"]):
        assert private not in response.text


async def test_disabled(relay_client, monkeypatch):
    monkeypatch.setattr(settings, "demo_intake_enabled", False)
    check(await relay_client.post(PATH, json=PAYLOAD, headers=HEADERS), 404)


@pytest.mark.parametrize("secret", [None, "wrong", "x" * 257, "bad\x00value", "é" * 44])
async def test_bad_authentication(relay_client, secret):
    headers = [("X-Foreman-Demo-Client-IP", "192.0.2.1"), ("Authorization", "Bearer ordinary"), ("Cookie", "session=ordinary")]
    if secret is not None:
        headers.append((b"X-Foreman-Demo-Relay-Secret", secret.encode("latin-1")))
    check(await relay_client.post(PATH, json=PAYLOAD, headers=headers), 403)


async def test_duplicate_authentication(relay_client):
    headers = list(HEADERS.items()) + [("X-Foreman-Demo-Relay-Secret", SECRET)]
    check(await relay_client.post(PATH, json=PAYLOAD, headers=headers), 403)


async def test_authentication_precedes_body_and_identity(relay_client):
    async def unreadable():
        raise AssertionError("Unauthenticated body was read")
        yield b""

    check(await relay_client.post(PATH, content=unreadable(), headers={"X-Foreman-Demo-Client-IP": "invalid"}), 403)


@pytest.mark.parametrize("identity", [None, "", "bad", "192.0.2.1, 192.0.2.2", "fe80::1%eth0",
                                           "[2001:db8::1]", "192.0.2.1:123", " 192.0.2.1", "1" * 46])
async def test_invalid_identity(relay_client, identity):
    headers = {"X-Foreman-Demo-Relay-Secret": SECRET, "X-Forwarded-For": "192.0.2.1"}
    if identity is not None:
        headers["X-Foreman-Demo-Client-IP"] = identity
    check(await relay_client.post(PATH, json=PAYLOAD, headers=headers), 403)


async def test_duplicate_identity(relay_client):
    headers = list(HEADERS.items()) + [("X-Foreman-Demo-Client-IP", "192.0.2.2")]
    check(await relay_client.post(PATH, json=PAYLOAD, headers=headers), 403)


@pytest.mark.parametrize(("value", "canonical"), [("192.0.2.1", "192.0.2.1"),
    ("2001:0DB8:0000::1", "2001:db8::1"), ("::ffff:192.0.2.1", "192.0.2.1")])
async def test_identity_normalization(relay_client, value, canonical):
    request = Request({"type": "http", "headers": [(b"x-foreman-demo-client-ip", value.encode())]})
    assert demo_intake.relay_client_identity(request) == canonical
    headers = {**HEADERS, "X-Foreman-Demo-Client-IP": value, "X-Forwarded-For": "malformed", "Forwarded": "for=attacker"}
    check(await relay_client.post(PATH, json=PAYLOAD, headers=headers), 202)
    assert admission.redis_command.await_args.args[3:] == admission.admission_keys(canonical)


@pytest.mark.parametrize("method", ["GET", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
async def test_methods(relay_client, method):
    check(await relay_client.request(method, PATH, headers=HEADERS), 405)


@pytest.mark.parametrize("content_type", ["text/plain", "application/x-www-form-urlencoded", "application/problem+json", ""])
async def test_media_type(relay_client, content_type):
    check(await relay_client.post(PATH, content=b"{}", headers={**HEADERS, "Content-Type": content_type}), 415)


@pytest.mark.parametrize("body", [b"{", b"null", b"[]", b"\xff", b"{}"])
async def test_invalid_json(relay_client, body):
    check(await relay_client.post(PATH, content=body, headers={**HEADERS, "Content-Type": "application/json"}), 422)


@pytest.mark.parametrize("changes", [{"email": "bad"}, {"unknown": "private"}, {"name": " "},
    {"name": "x" * 101}, {"reason": " "}, {"reason": "x" * 1001}, {"email": "a" * 256 + "@example.com"}])
async def test_schema_rejection(relay_client, changes):
    check(await relay_client.post(PATH, json={**PAYLOAD, **changes}, headers=HEADERS), 422)


@pytest.mark.parametrize("changes", [{}, {"name": "x" * 100, "reason": "x" * 1000},
                                           {"name": " Applicant ", "reason": " Evaluate "}])
async def test_valid_accepted(relay_client, changes, monkeypatch):
    validate = demo_intake.DemoRequestInput.model_validate_json
    observed = []

    def capture(body):
        parsed = validate(body)
        observed.append(parsed)
        return parsed

    monkeypatch.setattr(demo_intake.DemoRequestInput, "model_validate_json", capture)
    check(await relay_client.post(PATH, json={**PAYLOAD, **changes}, headers=HEADERS), 202)
    assert observed[0].name == changes.get("name", PAYLOAD["name"]).strip()
    assert observed[0].reason == changes.get("reason", PAYLOAD["reason"]).strip()


@pytest.mark.parametrize("extra", [0, 1])
@pytest.mark.parametrize("declared_length", [None, "1"])
async def test_actual_stream_limit(relay_client, extra, declared_length):
    raw = json.dumps(PAYLOAD).encode()
    body = raw + b" " * (16384 + extra - len(raw))
    sent = []

    async def chunks():
        for offset in range(0, len(body), 1024):
            sent.append(offset)
            yield body[offset:offset + 1024]
        if extra:
            raise AssertionError("Oversized body was not stopped promptly")

    headers = {**HEADERS, "Content-Type": "application/json"}
    if declared_length is not None:
        headers["Content-Length"] = declared_length
    check(await relay_client.post(PATH, content=chunks(), headers=headers), 413 if extra else 202)
    assert sent


@pytest.mark.parametrize("result", [[0, 42], None, [1, 5], [True, 0]])
async def test_admission_failure(relay_client, result):
    admission.redis_command.return_value = result
    response = await relay_client.post(PATH, json=PAYLOAD, headers=HEADERS)
    assert response.status_code == (429 if result == [0, 42] else 503)
    if response.status_code == 429:
        assert response.headers["Retry-After"] == "42"
    demo_intake.create_demo_request.assert_not_awaited()
    admission.redis_command.assert_awaited_once()


@pytest.mark.parametrize("duplicate", [False, True])
async def test_committed_acceptance(relay_client, duplicate):
    from uuid import uuid4
    completed = []
    async def persist(*args, **kwargs):
        completed.append(kwargs)
        return None if duplicate else uuid4()
    demo_intake.create_demo_request.side_effect = persist
    response = await relay_client.post(PATH, json=PAYLOAD, headers=HEADERS)
    assert response.status_code == 202
    assert response.json() == {"status": "accepted"}
    assert completed == [PAYLOAD]
    demo_intake.create_demo_request.assert_awaited_once()
    admission.redis_command.assert_awaited_once()


async def test_persistence_failure_no_refund(relay_client):
    from sqlalchemy.exc import SQLAlchemyError
    demo_intake.create_demo_request.side_effect = SQLAlchemyError("PRIVATE_FAILURE")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as client:
        response = await client.post(PATH, json=PAYLOAD, headers=HEADERS)
    assert response.status_code == 500
    assert "PRIVATE_FAILURE" not in response.text
    assert "accepted" not in response.text
    admission.redis_command.assert_awaited_once()
    demo_intake.create_demo_request.assert_awaited_once()


async def test_redis_outage_no_persistence(relay_client):
    admission.redis_command.side_effect = redis_client.RedisUnavailable("PRIVATE_FAILURE")
    response = await relay_client.post(PATH, json=PAYLOAD, headers=HEADERS)
    assert response.status_code == 503
    assert "PRIVATE_FAILURE" not in response.text
    admission.redis_command.assert_awaited_once()
    demo_intake.create_demo_request.assert_not_awaited()


async def test_database_persistence_duplicates_and_owner_queue(client, db_session, monkeypatch):
    """Requires the existing guarded disposable foreman_test fixtures."""
    import asyncio
    from sqlalchemy import func, select
    from app.db.models import DemoRequest, User
    from app.auth.tokens import create_access_token
    monkeypatch.setattr(settings, "demo_intake_enabled", True)
    monkeypatch.setattr(settings, "demo_intake_relay_secret", SecretStr(SECRET))
    monkeypatch.setattr(admission, "redis_command", AsyncMock(return_value=[1, 0]))
    responses = await asyncio.gather(*(client.post(PATH, json=PAYLOAD,
        headers={**HEADERS, "X-Foreman-Demo-Client-IP": f"192.0.2.{i}"}) for i in range(1, 6)))
    assert all(response.status_code == 202 for response in responses)
    assert await db_session.scalar(select(func.count()).select_from(DemoRequest)) == 1
    record = await db_session.scalar(select(DemoRequest))
    owner = User(email="owner@example.com", password_hash="synthetic", is_owner=True)
    applicant = User(email=PAYLOAD["email"], password_hash="synthetic")
    db_session.add_all([owner, applicant])
    await db_session.commit()
    headers = {"Authorization": f"Bearer {create_access_token(owner.id)}"}
    queued = await client.get("/demo-requests", headers=headers)
    assert queued.status_code == 200 and queued.json()[0]["id"] == str(record.id)
    approved = await client.post(f"/demo-requests/{record.id}/approve", headers=headers)
    assert approved.status_code == 200
    assert (await client.post(PATH, json=PAYLOAD, headers=HEADERS)).status_code == 202
    pending = await db_session.scalar(select(DemoRequest).where(DemoRequest.status == "pending"))
    denied = await client.post(f"/demo-requests/{pending.id}/deny", headers=headers)
    assert denied.status_code == 200
