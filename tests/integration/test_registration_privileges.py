"""Exercise registration through a real login with the deployed column grants."""
import os
import secrets
from datetime import datetime, timezone
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.auth.tokens import create_access_token
from app.core.email_delivery import require_safe_email_db_role, verify_mailbox
from app.db.models import DemoRequest, User
from app.db.session import get_session
from app.main import app
TEST_DATABASE_URL = os.environ["TEST_DATABASE_URL"]


@pytest_asyncio.fixture
async def restricted_runtime(setup_and_teardown_db):
    admin = setup_and_teardown_db
    suffix = uuid4().hex[:12]
    runtime, operator = f"registration_app_{suffix}", f"registration_operator_{suffix}"
    password = secrets.token_hex(24)
    async with admin.begin() as session:
        for role in (runtime, operator):
            await session.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD '{password}' "
                                       "NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"))
        for statement in (
            f"GRANT CONNECT ON DATABASE foreman_test TO {runtime}, {operator}",
            f"GRANT USAGE ON SCHEMA public TO {runtime}, {operator}",
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {runtime}",
            f"REVOKE INSERT, UPDATE, TRIGGER ON users FROM PUBLIC, {runtime}",
            f"GRANT INSERT (id,email,password_hash,updated_at,created_at) ON users TO {runtime}",
            f"GRANT UPDATE (is_demo,demo_expires_at,updated_at) ON users TO {runtime}",
            f"REVOKE ALL ON email_delivery_reservations FROM PUBLIC, {runtime}",
            f"GRANT SELECT,INSERT ON email_delivery_reservations TO {runtime}",
            f"GRANT UPDATE (dispatch_started_at,outcome,settled_at,provider_message_id) "
            f"ON email_delivery_reservations TO {runtime}",
            f"GRANT SELECT (id,email), UPDATE (verified_email,email_verified_at,updated_at) ON users TO {operator}",
        ):
            await session.execute(text(statement))
    engines = [create_async_engine(make_url(TEST_DATABASE_URL).set(username=role, password=password),
                                  poolclass=NullPool, hide_parameters=True)
               for role in (runtime, operator)]
    factory, operator_factory = [async_sessionmaker(engine, expire_on_commit=False) for engine in engines]
    inserted_columns = []

    @event.listens_for(engines[0].sync_engine, "before_cursor_execute")
    def record_columns(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO users ("):
            inserted_columns.append(set(statement.split("(", 1)[1].split(")", 1)[0].split(", ")))

    async def runtime_session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_session] = runtime_session
    try:
        async with factory() as session:
            assert await session.scalar(text("SELECT current_user")) == runtime
            await require_safe_email_db_role(session)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as client:
            yield client, factory, operator_factory, inserted_columns
    finally:
        app.dependency_overrides.pop(get_session, None)
        for engine in engines:
            await engine.dispose()
        async with admin.begin() as session:
            for role in (runtime, operator):
                await session.execute(text(f"DROP OWNED BY {role}"))
                await session.execute(text(f"DROP ROLE {role}"))


async def register(client):
    payload = {"email": "restricted-registration@example.com", "password": "RegistrationTestPassword123!"}
    response = await client.post("/auth/register", json=payload)
    assert response.status_code == 201
    return UUID(response.json()["id"]), payload


async def test_registration_and_authentication_with_staging_grants(restricted_runtime):
    client, factory, _, columns = restricted_runtime
    identity, payload = await register(client)
    assert columns == [{"id", "email", "password_hash"}]
    async with factory() as session:
        user = await session.get(User, identity)
        assert user.verified_email is None and user.email_verified_at is None
        assert user.demo_expires_at is None and not user.is_demo and not user.is_owner
        assert user.password_hash != payload["password"]
    login = await client.post("/auth/login", json=payload)
    assert login.status_code == 200
    headers = {"Authorization": "Bearer " + login.json()["access_token"]}
    me = await client.get("/auth/me", headers=headers)
    assert me.status_code == 200 and not me.json()["can_invoke"]
    assert (await client.post("/auth/refresh")).status_code == 401
    refresh = await client.post("/auth/refresh", headers={"X-CSRF-Token": client.cookies["csrf_token"]})
    assert refresh.status_code == 200
    logout = await client.post("/auth/logout", headers={"X-CSRF-Token": client.cookies["csrf_token"]})
    assert logout.status_code == 204


@pytest.mark.parametrize("field,value", [
    ("verified_email", "restricted-registration@example.com"),
    ("email_verified_at", datetime.now(timezone.utc)),
    ("demo_expires_at", datetime.now(timezone.utc)),
    ("is_demo", True), ("is_owner", True),
])
async def test_explicit_protected_registration_fields_still_denied(restricted_runtime, field, value):
    client, factory, _, _ = restricted_runtime
    response = await client.post("/auth/register", json={
        "email": "restricted-registration@example.com", "password": "RegistrationTestPassword123!",
        field: value.isoformat() if isinstance(value, datetime) else value,
    })
    assert response.status_code == 422
    async with factory() as session:
        session.add(User(email="restricted-registration@example.com", password_hash="test-only", **{field: value}))
        with pytest.raises(DBAPIError) as denied:
            await session.flush()
        assert denied.value.orig.sqlstate == "42501"
        await session.rollback()


async def test_operator_verification_and_owner_demo_decision(restricted_runtime, setup_and_teardown_db):
    client, factory, operator_factory, _ = restricted_runtime
    identity, payload = await register(client)
    async with setup_and_teardown_db.begin() as session:
        owner = User(email="restricted-owner@example.com", password_hash="test-only", is_owner=True)
        session.add(owner)
        await session.flush()
        owner_id = owner.id
    response = await client.post("/demo-requests", json={
        "email": payload["email"], "name": "Restricted test", "reason": "Permission regression",
    })
    assert response.status_code == 202
    async with setup_and_teardown_db() as session:
        request = await session.scalar(select(DemoRequest).where(DemoRequest.email == payload["email"]))
        request_id = request.id
    route = f"/demo-requests/{request_id}/approve"
    denied = await client.post(route, headers={"Authorization": "Bearer " + create_access_token(identity)})
    assert denied.status_code == 403
    async with factory() as session:
        assert not (await session.get(User, identity)).is_demo
        with pytest.raises(DBAPIError):
            await verify_mailbox(session, identity, payload["email"])
        await session.rollback()
    approved = await client.post(route, headers={"Authorization": "Bearer " + create_access_token(owner_id)})
    assert approved.status_code == 200
    async with operator_factory.begin() as session:
        assert await verify_mailbox(session, identity, payload["email"])
    async with factory() as session:
        user = await session.get(User, identity)
        assert user.is_demo and user.demo_expires_at > datetime.now(timezone.utc)
        assert not user.is_owner
        assert user.verified_email == payload["email"] and user.email_verified_at is not None
        await require_safe_email_db_role(session)
