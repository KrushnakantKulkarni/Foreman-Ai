"""Cooperative maintenance for the supported single-worker deployment."""

import asyncio
from contextlib import asynccontextmanager

from fastapi import HTTPException, Request
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from app.db.session import engine
from app.documents.ingestion import cleanup_resource

# PostgreSQL two-integer key, scoped to the database: FORE / B008.
LOCK_KEY = {"namespace": 0x464F5245, "purpose": 8}
INTERRUPTED_EXECUTION = "interrupted_execution"
COORDINATION_TIMEOUT = 5


class MaintenanceRefused(Exception):
    """A refusal reason safe for operator output."""


class MaintenanceLock:
    def __init__(self, connection: AsyncConnection, pid: int, exclusive: bool):
        self.connection = connection
        self.pid = pid
        self.mode = "ExclusiveLock" if exclusive else "ShareLock"
        self._probe = asyncio.Lock()
        self._lost = False

    async def verify(self) -> None:
        async with self._probe:
            await self._verify_connection()

    async def _verify_connection(self) -> None:
        try:
            async with asyncio.timeout(COORDINATION_TIMEOUT):
                if self._lost or not self.connection.in_transaction():
                    raise MaintenanceRefused("coordination lock lost")
                owns_lock = await self.connection.scalar(text("""
                    SELECT pg_backend_pid() = :pid AND EXISTS (
                        SELECT 1 FROM pg_locks
                        WHERE locktype = 'advisory' AND pid = pg_backend_pid()
                          AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
                          AND classid = :namespace AND objid = :purpose
                          AND objsubid = 2 AND mode = :mode AND granted
                    )
                """), {**LOCK_KEY, "pid": self.pid, "mode": self.mode})
                if not owns_lock:
                    raise MaintenanceRefused("coordination lock lost")
        except (SQLAlchemyError, OSError, TimeoutError, MaintenanceRefused):
            self._lost = True
            raise MaintenanceRefused("coordination lock lost") from None
        except asyncio.CancelledError:
            # A cancelled probe can leave its transaction unusable.
            self._lost = True
            raise


@asynccontextmanager
async def maintenance_lock(*, exclusive=False, read_only=False, database=None):
    """Pin one backend in a single transaction, even through transaction pooling."""
    dedicated = create_async_engine(
        engine.url, poolclass=NullPool, hide_parameters=True,
        connect_args={"connect_timeout": COORDINATION_TIMEOUT},
    )
    connection = None
    driver = None

    async def close_connection():
        await connection.close()
        if driver is not None and not driver.closed:
            await driver.close()
            if not driver.closed:
                raise OSError("Dedicated PostgreSQL connection remained open")

    try:
        async with asyncio.timeout(COORDINATION_TIMEOUT):
            connection = await dedicated.connect()
            driver = (await connection.get_raw_connection()).driver_connection
            transaction = await connection.begin()
            if read_only or not exclusive:
                await connection.execute(text("SET TRANSACTION READ ONLY"))
            identity, pid = (await connection.execute(
                text("SELECT current_database(), pg_backend_pid()")
            )).one()
            if identity != engine.url.database or (database is not None and identity != database):
                raise MaintenanceRefused("database identity mismatch")
            function = "pg_try_advisory_xact_lock" if exclusive else "pg_try_advisory_xact_lock_shared"
            held = await connection.scalar(text(f"SELECT {function}(:namespace, :purpose)"), LOCK_KEY)
            if not held:
                raise MaintenanceRefused("conflicting application worker or maintenance session")
            lock = MaintenanceLock(connection, pid, exclusive)
            await lock.verify()
        yield lock
        if exclusive and not read_only:
            await transaction.commit()
    finally:
        try:
            if connection is not None:
                await cleanup_resource(close_connection, "maintenance connection")
        finally:
            await cleanup_resource(dedicated.dispose, "maintenance engine")


async def verify_worker(request: Request) -> None:
    lock = getattr(request.app.state, "maintenance_lock", None)
    if lock is None:
        raise MaintenanceRefused("worker coordination unavailable")
    await lock.verify()


async def require_worker(request: Request) -> None:
    try:
        await verify_worker(request)
    except MaintenanceRefused:
        raise HTTPException(503, detail={"code": "maintenance_unavailable"}) from None
