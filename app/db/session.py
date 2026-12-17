#db/sessions.py
from collections.abc import AsyncGenerator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from app.core.config import settings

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


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """
    FastAPI dependency. Yields one session per request, guarantees cleanup.
    Usage in routes: session: AsyncSession = Depends(get_session)
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
