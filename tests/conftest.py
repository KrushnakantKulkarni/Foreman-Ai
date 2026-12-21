import os
import sys
import asyncio

import pytest
import pytest_asyncio
import httpx

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    create_async_engine,
    async_sessionmaker,
)

if sys.platform == "win32":
    asyncio.set_event_loop_policy(
        asyncio.WindowsSelectorEventLoopPolicy()
    )

TEST_DATABASE_URL = os.environ["TEST_DATABASE_URL"]

if make_url(TEST_DATABASE_URL).database != "foreman_test":
    raise RuntimeError(
        "Tests must only run against foreman_test"
    )

os.environ["DATABASE_URL"] = TEST_DATABASE_URL

from app.main import app
from app.db.models import Base
from app.db.session import engine as app_engine


@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"


@pytest_asyncio.fixture(scope="function", autouse=True)
async def setup_and_teardown_db():
    """Recreate test tables for strict isolation."""

    if app_engine.url != make_url(TEST_DATABASE_URL):
        raise RuntimeError("Application database mismatch")

    engine = create_async_engine(TEST_DATABASE_URL, echo=False)

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
            from sqlalchemy import text

            await conn.execute(
                text(
                    "INSERT INTO feature_flags (name, enabled) "
                    "VALUES ('INVOKES_ENABLED', true)"
                )
            )

        async_session = async_sessionmaker(
            engine, expire_on_commit=False
        )

        yield async_session

    finally:
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.drop_all)
        finally:
            await engine.dispose()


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
