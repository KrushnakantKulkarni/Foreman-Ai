"""
LangGraph PostgresSaver wrapper for checkpointing agent execution state.
"""

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import AsyncConnection
from psycopg.rows import dict_row

from app.core.config import settings
from app.documents.ingestion import cleanup_resource


class CheckpointerWrapper:
    """Own one connection for a saver that already serializes cursor access."""

    def __init__(self):
        self.connection = None
        self.saver = None

    async def setup(self) -> None:
        if self.connection is None:
            conn_string = settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)
            self.connection = await AsyncConnection.connect(
                conn_string, autocommit=True, row_factory=dict_row, prepare_threshold=None, connect_timeout=5,
            )
            self.saver = AsyncPostgresSaver(self.connection)
        if settings.checkpoint_auto_setup:
            await self.saver.setup()

    async def close(self) -> None:
        if self.connection is not None:
            await self.connection.close()
            if not self.connection.closed:
                raise OSError("Checkpoint connection remained open")
            self.connection = None


def get_checkpointer() -> CheckpointerWrapper:
    """
    Initialize and return a CheckpointerWrapper instance.
    """
    return CheckpointerWrapper()


async def setup_checkpointer() -> CheckpointerWrapper:
    """
    Open the checkpointer and optionally initialize checkpoint tables.
    """
    checkpointer = get_checkpointer()
    try:
        await checkpointer.setup()
    except BaseException:
        await cleanup_resource(checkpointer.close, "checkpointer")
        raise
    return checkpointer
