"""
LangGraph PostgresSaver wrapper for checkpointing agent execution state.
"""

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool

from app.core.config import settings


class CheckpointerWrapper:
    """Wrapper to manage the connection pool and AsyncPostgresSaver lifecycle."""
    
    def __init__(self):
        # Replace '+psycopg' with standard 'postgresql://' for psycopg_pool compatibility
        conn_string = settings.database_url.replace("postgresql+psycopg://", "postgresql://")
        
        self.pool = AsyncConnectionPool(
            conninfo=conn_string,
            min_size=1,
            max_size=10,
            open=False,
            kwargs={"autocommit": True},
        )
        self.saver = AsyncPostgresSaver(self.pool)

    async def setup(self) -> None:
        """Open the pool and optionally initialize checkpoint tables."""
        await self.pool.open()
        if settings.checkpoint_auto_setup:
            await self.saver.setup()

    async def close(self) -> None:
        """Close the connection pool."""
        await self.pool.close()


def get_checkpointer() -> CheckpointerWrapper:
    """
    Initialize and return a CheckpointerWrapper instance.
    """
    return CheckpointerWrapper()


async def setup_checkpointer() -> CheckpointerWrapper:
    """
    Initialize checkpointer, open pool, and create checkpoint tables.
    """
    checkpointer = get_checkpointer()
    await checkpointer.setup()
    return checkpointer
