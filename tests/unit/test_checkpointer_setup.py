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
    readiness = AsyncMock()
    monkeypatch.setattr(postgres_saver, 'verify_checkpoint_schema', readiness)

    if auto_setup:
        with pytest.raises(postgres_saver.CheckpointSchemaError, match='CHECKPOINT_AUTO_SETUP=false'):
            await wrapper.setup()
        connect.assert_not_awaited()
        saver.setup.assert_not_awaited()
        return
    await wrapper.setup()

    connect.assert_awaited_once_with(settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1),
                                     autocommit=True, row_factory=postgres_saver.dict_row,
                                     prepare_threshold=None, connect_timeout=5)
    factory.assert_called_once_with(connection)

    saver.setup.assert_not_awaited()
    readiness.assert_awaited_once_with(connection)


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
    monkeypatch.setattr(postgres_saver, 'verify_checkpoint_schema', AsyncMock(side_effect=RuntimeError('setup failed')))
    with pytest.raises(RuntimeError, match="setup failed"):
        await postgres_saver.setup_checkpointer()
    assert resource_admission_blocked.is_set()


@pytest.mark.parametrize('fault', [None, 'migration', 'missing-index', 'invalid-index', 'unready-index', 'wrong-schema', 'column'])
async def test_readiness_is_read_only_and_rejects_inconsistent_schema(monkeypatch, fault):
    from sqlalchemy.engine import make_url
    tables, indexes, primary = postgres_saver.checkpoint_requirements()
    identity = {'database': make_url(settings.database_url).database, 'schema': 'public'}
    objects = [{'relname': name, 'relkind': 'r', 'resolved': True} for name in tables]
    versions = [{'v': value} for value in range(len(postgres_saver.AsyncPostgresSaver.MIGRATIONS))]
    columns = [{'relname': name, 'attname': field, 'type': kind, 'attnotnull': required}
               for name, fields in tables.items() for field, (kind, required) in fields.items()]
    usable = [dict(table_name=name, index_name=name+'_pkey', indisprimary=True, indisunique=True,
                   indisvalid=True, indisready=True, plain=True, fields=fields) for name, fields in primary.items()]
    usable += [dict(table_name=table, index_name=name, indisprimary=False, indisunique=False,
                    indisvalid=True, indisready=True, plain=True, fields=fields) for name, (table, fields) in indexes.items()]
    if fault == 'migration': versions.pop()
    if fault == 'missing-index': usable.pop()
    if fault == 'invalid-index': usable[-1]['indisvalid'] = False
    if fault == 'unready-index': usable[-1]['indisready'] = False
    if fault == 'wrong-schema': identity['schema'] = 'unexpected'
    if fault == 'column': columns[-1]['type'] = 'unexpected'
    results = [identity, objects, versions, columns, usable]

    async def execute(statement, parameters=None):
        assert statement.strip().startswith('SELECT')
        value = results.pop(0)
        return SimpleNamespace(fetchone=AsyncMock(return_value=value), fetchall=AsyncMock(return_value=value))

    connection = SimpleNamespace(execute=AsyncMock(side_effect=execute))
    if fault:
        with pytest.raises(postgres_saver.CheckpointSchemaError, match='offline bootstrap'):
            await postgres_saver.verify_checkpoint_schema(connection)
    else:
        await postgres_saver.verify_checkpoint_schema(connection)
        assert not results
