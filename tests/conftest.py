import os
import sys
import asyncio
import ipaddress
import socket
from contextlib import nullcontext

import pytest
import pytest_asyncio
import httpx

from sqlalchemy.engine import make_url
from sqlalchemy import text
from sqlalchemy.pool import NullPool
from sqlalchemy.ext.asyncio import (
    create_async_engine,
    async_sessionmaker,
)

if sys.platform == "win32":
    asyncio.set_event_loop_policy(
        asyncio.WindowsSelectorEventLoopPolicy()
    )

TEST_DATABASE_URL = os.environ["TEST_DATABASE_URL"]
test_url = make_url(TEST_DATABASE_URL)
expected_ports = {5433} if sys.platform == "win32" else {5433, 5432}

if (
    test_url.drivername != "postgresql+psycopg"
    or test_url.host not in {"127.0.0.1", "::1", "localhost"}
    or test_url.port not in expected_ports
    or test_url.database != "foreman_test"
    or test_url.query
    or any(name.upper().startswith("PG") for name in os.environ)
):
    raise RuntimeError("Unsafe isolated PostgreSQL test target or environment")

if "DATABASE_URL" in os.environ and make_url(os.environ["DATABASE_URL"]) != test_url:
    raise RuntimeError("Application database environment mismatch")

os.environ["DATABASE_URL"] = TEST_DATABASE_URL

from app.main import app
from app.core.maintenance import maintenance_lock
from app.db.models import Base
from app.db.session import engine as app_engine
from app.documents.ingestion import resource_admission_blocked


_session_diagnostics = None
if os.environ.get("B010_SESSION_DIAGNOSTICS") == "1":
    from scripts import b010_session_diagnostics as _session_diagnostics
    _session_diagnostics.install(app_engine)
    create_async_engine = _session_diagnostics.wrap_engine_factory(create_async_engine, "fixture")

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(item):
        _session_diagnostics.begin_test()

    def pytest_sessionfinish(session, exitstatus):
        _session_diagnostics.finish()


@pytest.fixture(autouse=True)
def clean_resource_admission():
    resource_admission_blocked.clear()
    yield
    resource_admission_blocked.clear()


@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"


@pytest_asyncio.fixture(scope="function", autouse=True)
async def setup_and_teardown_db():
    """Recreate test tables for strict isolation."""

    if app_engine.url != test_url:
        raise RuntimeError("Application database mismatch")

    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool, hide_parameters=True)

    try:
        async with engine.begin() as conn:
            if await conn.scalar(text("SELECT current_database()")) != "foreman_test":
                raise RuntimeError("Connected database is not foreman_test")
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(
                text(
                    "INSERT INTO feature_flags (name, enabled) "
                    "VALUES ('INVOKES_ENABLED', true)"
                )
            )

        from app.checkpointer.postgres_saver import setup_checkpointer
        from app.documents.ingestion import cleanup_resource
        with (_session_diagnostics.fixture_source() if _session_diagnostics else nullcontext()):
            bootstrap = await setup_checkpointer(offline=True)
        await cleanup_resource(bootstrap.close, 'test offline checkpoint bootstrap')

        async_session = async_sessionmaker(
            engine, expire_on_commit=False
        )

        yield async_session

    finally:
        try:
            async with engine.begin() as conn:
                if await conn.scalar(text("SELECT current_database()")) != "foreman_test":
                    raise RuntimeError("Connected database is not foreman_test")
                await conn.run_sync(Base.metadata.drop_all)
        finally:
            await engine.dispose()
            await app_engine.dispose()


@pytest_asyncio.fixture(autouse=True)
async def maintenance_worker(setup_and_teardown_db):
    # Covers direct ASGITransport callers using the same real lock as lifespan.
    async with maintenance_lock() as lock:
        app.state.maintenance_lock = lock
        try:
            yield
        finally:
            app.state.maintenance_lock = None


@pytest.fixture(autouse=True)
def loopback_network_only(monkeypatch):
    def check_host(host):
        if host in (None, "localhost"):
            return
        try:
            if ipaddress.ip_address(host).is_loopback:
                return
        except ValueError:
            pass
        raise AssertionError("External network access during backend test")

    resolve = socket.getaddrinfo

    def local_resolve(host, *args, **kwargs):
        check_host(host)
        return resolve(host, *args, **kwargs)

    def restrict(connect):
        def local_connect(sock, address):
            if sock.family in {socket.AF_INET, socket.AF_INET6}:
                check_host(address[0])
            return connect(sock, address)
        return local_connect

    monkeypatch.setattr(socket, "getaddrinfo", local_resolve)
    monkeypatch.setattr(socket.socket, "connect", restrict(socket.socket.connect))
    monkeypatch.setattr(socket.socket, "connect_ex", restrict(socket.socket.connect_ex))


@pytest_asyncio.fixture
async def client(setup_and_teardown_db):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as ac:
        yield ac

@pytest_asyncio.fixture
async def db_session(setup_and_teardown_db):
    async with setup_and_teardown_db() as session:
        yield session
@pytest.fixture(autouse=True)
def mock_redis_admission(monkeypatch):
    from unittest.mock import AsyncMock
    from app.core import rate_limiter

    async def fake_command(*args):
        script = args[1]

        if script == rate_limiter.RATE_LIMIT_SCRIPT:
            return [1, 60]

        if script == rate_limiter.ACQUIRE_LEASE_SCRIPT:
            return 1

        if script == rate_limiter.RELEASE_LEASE_SCRIPT:
            return 1

        raise AssertionError("Unexpected Redis command")

    command = AsyncMock(side_effect=fake_command)

    monkeypatch.setattr(
        rate_limiter,
        "redis_command",
        command,
    )

    return command
