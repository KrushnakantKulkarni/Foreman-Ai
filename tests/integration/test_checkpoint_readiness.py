import pytest
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from unittest.mock import AsyncMock

from app.checkpointer.postgres_saver import (
    AsyncPostgresSaver, CheckpointSchemaError, checkpoint_requirements,
    require_checkpoint_schema, setup_checkpointer,
)
from app.core.config import settings
from app.core.maintenance import maintenance_lock, MaintenanceRefused
from app.main import app, lifespan


@pytest.fixture
def maintenance_worker():
    # These tests explicitly control offline setup and real lifespan protection.
    pass


async def sql(statement, params=None):
    async with await AsyncConnection.connect(
        settings.database_url.replace('postgresql+psycopg://', 'postgresql://', 1),
        autocommit=True, row_factory=dict_row,
    ) as connection:
        cursor = await connection.execute(statement, params)
        return await cursor.fetchall() if cursor.description else []


async def bootstrap():
    checkpoint = await setup_checkpointer(offline=True)
    assert checkpoint.connection.autocommit
    await checkpoint.close()
    assert checkpoint.connection is None


async def test_empty_offline_bootstrap_repeated_and_data_preserved():
    tables, _, _ = checkpoint_requirements()
    await sql('DROP TABLE ' + ','.join('public.' + name for name in tables) + ' CASCADE')
    with pytest.raises(CheckpointSchemaError, match='offline bootstrap'):
        async with lifespan(app):
            pytest.fail('Missing checkpoint schema permitted startup')
    assert app.state.maintenance_lock is None
    async with maintenance_lock(exclusive=True):
        pass
    await bootstrap()
    await sql("INSERT INTO public.checkpoints(thread_id,checkpoint_id,checkpoint,metadata) VALUES ('offline-sentinel','1','{}','{}')")
    await bootstrap()
    assert len(await sql("SELECT 1 FROM public.checkpoints WHERE thread_id='offline-sentinel'")) == 1
    async with lifespan(app):
        assert app.state.maintenance_lock is not None
    await sql("DELETE FROM public.checkpoints WHERE thread_id='offline-sentinel'")


async def test_warm_runtime_has_no_migrations_and_preserves_maintenance(monkeypatch):
    ddl = AsyncMock(side_effect=AssertionError('Runtime checkpoint DDL'))
    monkeypatch.setattr(AsyncPostgresSaver, 'setup', ddl)
    async with lifespan(app):
        await require_checkpoint_schema()
        await app.state.maintenance_lock.verify()
        with pytest.raises(MaintenanceRefused, match='conflicting'):
            async with maintenance_lock(exclusive=True):
                pytest.fail('Maintenance protection lost')
    ddl.assert_not_awaited()


async def test_pending_migration_refuses_startup_and_releases_guard():
    last = len(AsyncPostgresSaver.MIGRATIONS) - 1
    await sql('DELETE FROM public.checkpoint_migrations WHERE v=%s', (last,))
    try:
        with pytest.raises(CheckpointSchemaError):
            async with lifespan(app):
                pytest.fail('Pending checkpoint migration permitted startup')
        assert app.state.maintenance_lock is None
        async with maintenance_lock(exclusive=True):
            pass
    finally:
        await bootstrap()


async def test_missing_index_refuses_startup():
    _, indexes, _ = checkpoint_requirements()
    name = next(iter(indexes))
    migration = next(statement for statement in AsyncPostgresSaver.MIGRATIONS if f' {name} ' in statement)
    await sql('DROP INDEX public.' + name)
    try:
        with pytest.raises(CheckpointSchemaError):
            async with lifespan(app):
                pytest.fail('Missing checkpoint index permitted startup')
    finally:
        await sql(migration)


async def test_bootstrap_refuses_active_worker():
    async with lifespan(app):
        with pytest.raises(CheckpointSchemaError, match='other database sessions'):
            await setup_checkpointer(offline=True)
        await app.state.maintenance_lock.verify()


async def test_runtime_auto_setup_true_refused_without_ddl(monkeypatch):
    monkeypatch.setattr(settings, 'checkpoint_auto_setup', True)
    ddl = AsyncMock(side_effect=AssertionError('Unsafe lazy DDL'))
    monkeypatch.setattr(AsyncPostgresSaver, 'setup', ddl)
    with pytest.raises(CheckpointSchemaError, match='CHECKPOINT_AUTO_SETUP=false'):
        async with lifespan(app):
            pytest.fail('Unsafe auto setup permitted')
    ddl.assert_not_awaited()
    async with maintenance_lock(exclusive=True):
        pass


@pytest.mark.parametrize('fault', ['identity', 'quiescence'])
async def test_operator_bootstrap_refuses_wrong_identity_or_missing_attestation(fault, monkeypatch):
    import argparse
    import runpy
    from sqlalchemy.engine import make_url
    from app.checkpointer import postgres_saver
    operation = runpy.run_path('scripts/recover-interrupted.py')['recover']
    url = make_url(settings.database_url)
    args = argparse.Namespace(host=url.host, port=url.port, database=url.database,
        apply=True, workers_stopped=True, resources_stopped=True, maintenance_stopped=True,
        operation='checkpoint-bootstrap')
    if fault == 'identity': args.database = 'wrong-database'
    if fault == 'quiescence': args.maintenance_stopped = False
    forbidden = AsyncMock(side_effect=AssertionError('Unauthorized bootstrap'))
    monkeypatch.setattr(postgres_saver, 'setup_checkpointer', forbidden)
    with pytest.raises(MaintenanceRefused):
        await operation(args)
    forbidden.assert_not_awaited()
