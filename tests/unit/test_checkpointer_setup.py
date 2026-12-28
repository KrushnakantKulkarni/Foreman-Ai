from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.checkpointer.postgres_saver import CheckpointerWrapper
from app.checkpointer import postgres_saver
from app.core.config import settings
from app.documents.ingestion import resource_admission_blocked


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_setup", [True, False])
async def test_checkpoint_setup_respects_configuration(
    monkeypatch, auto_setup
):
    monkeypatch.setattr(
        settings, "checkpoint_auto_setup", auto_setup
    )

    wrapper = CheckpointerWrapper()
    connection = object()
    connect = AsyncMock(return_value=connection)
    saver = AsyncMock()
    factory = Mock(return_value=saver)
    monkeypatch.setattr(postgres_saver, "AsyncConnection", SimpleNamespace(connect=connect))
    monkeypatch.setattr(postgres_saver, "AsyncPostgresSaver", factory)

    await wrapper.setup()

    connect.assert_awaited_once_with(settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1),
                                     autocommit=True, row_factory=postgres_saver.dict_row,
                                     prepare_threshold=None, connect_timeout=5)
    factory.assert_called_once_with(connection)

    if auto_setup:
        saver.setup.assert_awaited_once()
    else:
        saver.setup.assert_not_awaited()


@pytest.mark.asyncio
async def test_checkpoint_setup_propagates_connection_failure(monkeypatch):
    wrapper = CheckpointerWrapper()
    monkeypatch.setattr(postgres_saver, "AsyncConnection",
                        SimpleNamespace(connect=AsyncMock(side_effect=RuntimeError("connect failed"))))
    factory = Mock()
    monkeypatch.setattr(postgres_saver, "AsyncPostgresSaver", factory)
    with pytest.raises(RuntimeError, match="connect failed"):
        await wrapper.setup()
    factory.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [True, False])
async def test_checkpoint_close_checks_connection(closed):
    wrapper = CheckpointerWrapper()
    connection = SimpleNamespace(close=AsyncMock(), closed=closed)
    wrapper.connection = connection

    if closed:
        await wrapper.close()
        assert wrapper.connection is None
    else:
        with pytest.raises(OSError, match="remained open"):
            await wrapper.close()
        assert wrapper.connection is connection
    connection.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_setup_failure_preserves_primary_with_unconfirmed_close(monkeypatch):
    wrapper = CheckpointerWrapper()
    connection = SimpleNamespace(close=AsyncMock(side_effect=OSError("private cleanup error")))
    monkeypatch.setattr(postgres_saver, "get_checkpointer", lambda: wrapper)
    monkeypatch.setattr(postgres_saver, "AsyncConnection",
                        SimpleNamespace(connect=AsyncMock(return_value=connection)))
    monkeypatch.setattr(postgres_saver, "AsyncPostgresSaver",
                        lambda _: SimpleNamespace(setup=AsyncMock(side_effect=RuntimeError("setup failed"))))
    with pytest.raises(RuntimeError, match="setup failed"):
        await postgres_saver.setup_checkpointer()
    assert resource_admission_blocked.is_set()
