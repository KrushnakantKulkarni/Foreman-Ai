"""
LangGraph PostgresSaver wrapper for checkpointing agent execution state.
"""

import re

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.documents.ingestion import cleanup_resource


class CheckpointSchemaError(RuntimeError):
    """Sanitized operator-actionable checkpoint readiness failure."""


def checkpoint_requirements():
    """Interpret only the DDL forms in the pinned saver's trusted migrations."""
    tables, indexes, primary = {}, {}, {}
    for migration in AsyncPostgresSaver.MIGRATIONS:
        statement = migration.strip()
        table = re.fullmatch(r"CREATE TABLE IF NOT EXISTS (\w+)\s*\((.*)\);", statement, re.S)
        index = re.fullmatch(r"CREATE INDEX CONCURRENTLY IF NOT EXISTS (\w+) ON (\w+)\(([^)]+)\);", statement)
        alter = re.fullmatch(r"ALTER TABLE (\w+) (.*);", statement)
        if table:
            name, body = table.groups()
            columns = {}
            for line in body.splitlines():
                column = re.match(r"\s*(\w+) (INTEGER|TEXT|JSONB|BYTEA)\b(.*)", line)
                if column:
                    field, kind, tail = column.groups()
                    columns[field] = (kind.lower(), 'NOT NULL' in tail or 'PRIMARY KEY' in tail)
                    if 'PRIMARY KEY' in tail:
                        primary[name] = [field]
            key = re.search(r"PRIMARY KEY \(([^)]+)\)", body)
            if key:
                primary[name] = [value.strip() for value in key[1].split(',')]
                for field in primary[name]:
                    columns[field] = (columns[field][0], True)
            if not columns or name not in primary:
                raise CheckpointSchemaError('Checkpoint dependency schema requires review')
            tables[name] = columns
        elif index:
            name, table_name, fields = index.groups()
            indexes[name] = (table_name, [field.strip() for field in fields.split(',')])
        elif alter:
            table_name, action = alter.groups()
            drop = re.fullmatch(r'ALTER COLUMN (\w+) DROP not null', action)
            add = re.fullmatch(r"ADD COLUMN IF NOT EXISTS (\w+) TEXT NOT NULL DEFAULT ''", action)
            if drop:
                tables[table_name][drop[1]] = (tables[table_name][drop[1]][0], False)
            elif add:
                tables[table_name][add[1]] = ('text', True)
            else:
                raise CheckpointSchemaError('Checkpoint dependency schema requires review')
        elif statement != 'SELECT 1;':
            raise CheckpointSchemaError('Checkpoint dependency schema requires review')
    return tables, indexes, primary


async def verify_checkpoint_schema(connection) -> None:
    """Read catalogs and migration state only; never repair a runtime database."""
    try:
        tables, expected_indexes, primary = checkpoint_requirements()
        cursor = await connection.execute('SELECT current_database() AS database, current_schema() AS schema')
        identity = await cursor.fetchone()
        if identity != {'database': make_url(settings.database_url).database, 'schema': 'public'}:
            raise ValueError('Unexpected checkpoint target')
        cursor = await connection.execute('''
            SELECT c.relname, c.relkind, c.oid = to_regclass(c.relname)::oid AS resolved
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = ANY(%s)
        ''', (list(tables),))
        objects = await cursor.fetchall()
        if {row['relname'] for row in objects if row['relkind'] == 'r' and row['resolved']} != set(tables):
            raise ValueError('Missing checkpoint objects')
        cursor = await connection.execute('SELECT v FROM public.checkpoint_migrations ORDER BY v')
        if [row['v'] for row in await cursor.fetchall()] != list(range(len(AsyncPostgresSaver.MIGRATIONS))):
            raise ValueError('Pending or inconsistent checkpoint migrations')
        cursor = await connection.execute('''
            SELECT c.relname, a.attname, format_type(a.atttypid,a.atttypmod) AS type, a.attnotnull
            FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            JOIN pg_attribute a ON a.attrelid=c.oid
            WHERE n.nspname='public' AND c.relname=ANY(%s) AND a.attnum>0 AND NOT a.attisdropped
        ''', (list(tables),))
        columns = {(row['relname'], row['attname']): (row['type'], row['attnotnull']) for row in await cursor.fetchall()}
        if any(columns.get((table, field)) != definition for table, fields in tables.items() for field, definition in fields.items()):
            raise ValueError('Inconsistent checkpoint columns')
        cursor = await connection.execute('''
            SELECT t.relname AS table_name, c.relname AS index_name, i.indisvalid, i.indisready,
                i.indisprimary, i.indisunique, i.indpred IS NULL AND i.indexprs IS NULL AS plain,
                ARRAY(SELECT a.attname::text FROM unnest(i.indkey) WITH ORDINALITY k(num,position)
                    JOIN pg_attribute a ON a.attrelid=t.oid AND a.attnum=k.num ORDER BY k.position) AS fields
            FROM pg_index i JOIN pg_class t ON t.oid=i.indrelid JOIN pg_namespace n ON n.oid=t.relnamespace
            JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_namespace ni ON ni.oid=c.relnamespace
            WHERE n.nspname='public' AND ni.nspname='public' AND t.relname=ANY(%s)
        ''', (list(tables),))
        indexes = await cursor.fetchall()
        usable = [row for row in indexes if row['indisvalid'] and row['indisready'] and row['plain']]
        for table, fields in primary.items():
            if not any(row['table_name'] == table and row['indisprimary'] and row['indisunique'] and row['fields'] == fields for row in usable):
                raise ValueError('Invalid checkpoint primary key')
        for name, (table, fields) in expected_indexes.items():
            if not any(row['index_name'] == name and row['table_name'] == table and not row['indisunique'] and row['fields'] == fields for row in usable):
                raise ValueError('Invalid checkpoint index')
    except Exception:
        raise CheckpointSchemaError('Checkpoint schema is not ready; complete the approved offline bootstrap before starting workers') from None


class CheckpointerWrapper:
    """Own one connection for a saver that already serializes cursor access."""

    def __init__(self):
        self.connection = None
        self.saver = None

    async def setup(self, *, offline=False) -> None:
        if not offline and settings.checkpoint_auto_setup:
            raise CheckpointSchemaError('Runtime requires CHECKPOINT_AUTO_SETUP=false; initialize checkpoints offline')
        if self.connection is None:
            conn_string = settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)
            self.connection = await AsyncConnection.connect(
                conn_string, autocommit=True, row_factory=dict_row, prepare_threshold=None, connect_timeout=5,
            )
            self.saver = AsyncPostgresSaver(self.connection)
        if offline:
            checkpoint_requirements()
            cursor = await self.connection.execute('SELECT current_database() AS database, current_schema() AS schema')
            if await cursor.fetchone() != {'database': make_url(settings.database_url).database, 'schema': 'public'}:
                raise CheckpointSchemaError('Offline checkpoint bootstrap refused: database or schema identity mismatch')
            cursor = await self.connection.execute('''
                SELECT EXISTS(SELECT 1 FROM pg_stat_activity
                    WHERE datname=current_database() AND pid<>pg_backend_pid()) AS others
            ''')
            if (await cursor.fetchone())['others']:
                raise CheckpointSchemaError('Offline checkpoint bootstrap refused: other database sessions remain')
            await self.saver.setup()
        await verify_checkpoint_schema(self.connection)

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


async def setup_checkpointer(*, offline=False) -> CheckpointerWrapper:
    """
    Open a read-only-validated saver, or explicitly bootstrap in offline tooling.
    """
    checkpointer = get_checkpointer()
    try:
        if offline:
            await checkpointer.setup(offline=True)
        else:
            await checkpointer.setup()
    except BaseException:
        await cleanup_resource(checkpointer.close, "checkpointer")
        raise
    return checkpointer


async def require_checkpoint_schema() -> None:
    checkpointer = await setup_checkpointer()
    await cleanup_resource(checkpointer.close, 'checkpoint readiness connection')
