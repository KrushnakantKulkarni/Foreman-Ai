from unittest.mock import AsyncMock

import pytest

from app.checkpointer.postgres_saver import CheckpointerWrapper
from app.core.config import settings


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_setup", [True, False])
async def test_checkpoint_setup_respects_configuration(
    monkeypatch, auto_setup
):
    monkeypatch.setattr(
        settings, "checkpoint_auto_setup", auto_setup
    )

    wrapper = CheckpointerWrapper()
    wrapper.pool = AsyncMock()
    wrapper.saver = AsyncMock()

    await wrapper.setup()

    wrapper.pool.open.assert_awaited_once()

    if auto_setup:
        wrapper.saver.setup.assert_awaited_once()
    else:
        wrapper.saver.setup.assert_not_awaited()


@pytest.mark.asyncio
async def test_checkpoint_setup_propagates_pool_failure():
    wrapper = CheckpointerWrapper()
    wrapper.pool = AsyncMock()
    wrapper.saver = AsyncMock()

    wrapper.pool.open.side_effect = RuntimeError("pool failed")

    with pytest.raises(RuntimeError, match="pool failed"):
        await wrapper.setup()

    wrapper.saver.setup.assert_not_awaited()


@pytest.mark.asyncio
async def test_checkpoint_close_closes_pool():
    wrapper = CheckpointerWrapper()
    wrapper.pool = AsyncMock()

    await wrapper.close()

    wrapper.pool.close.assert_awaited_once()
