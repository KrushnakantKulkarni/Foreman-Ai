#db/sessions.py
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from app.core.config import settings
from app.documents.ingestion import cleanup_resource

# Create the async engine ONCE at module load.
# pool_pre_ping=True detects stale connections before they hit a route.
# pool_size + max_overflow sized for 1 uvicorn worker + transaction pooler (§11.7).
engine = create_async_engine(
    settings.database_url,
    pool_pre_ping=True,
    pool_size=5,
    max_overflow=5,
    echo=settings.log_level == "DEBUG",
    hide_parameters=True,
)

# Session factory — produces AsyncSession instances bound to the engine.
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,  # critical: prevents lazy-load after commit
)


async def close_session(session: AsyncSession) -> None:
    if not session.info.get("foreman_session_finished"):
        session.info["foreman_session_finished"] = True
        await cleanup_resource(session.close, "database session")


async def rollback_session(session: AsyncSession, *, timeout=5) -> bool:
    if session.info.get("foreman_session_finished"):
        return False

    async def rollback_and_finish():
        failed = False
        try:
            await session.rollback()
        except BaseException:
            failed = True
            raise
        finally:
            if failed or session.info.get("foreman_session_finished"):
                session.info["foreman_session_finished"] = True
                try:
                    await session.close()
                except BaseException:
                    await session.invalidate()
                    raise

    def quarantine():
        # The already-running owner closes only after rollback exits.
        session.info["foreman_session_finished"] = True

    return await cleanup_resource(rollback_and_finish, "database rollback", timeout=timeout, on_failure=quarantine)


@asynccontextmanager
async def managed_session(session: AsyncSession, *, commit=False):
    try:
        yield session
        if commit and not session.info.get("foreman_session_finished"):
            await session.commit()
    finally:
        # SQLAlchemy closes by rolling back any remaining transaction before pool return.
        await close_session(session)


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    async with managed_session(AsyncSessionLocal(), commit=True) as session:
        yield session
