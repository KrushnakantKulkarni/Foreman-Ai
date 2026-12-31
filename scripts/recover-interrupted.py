"""Offline recovery. Shut down all workers and verify resource termination first."""

import argparse
import asyncio
import os
import sys
from pathlib import Path
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.idempotency import reconcile_interrupted_run
from app.core.maintenance import INTERRUPTED_EXECUTION, MaintenanceRefused, maintenance_lock
from app.db.repository import DocumentRepository, ThreadRepository
from app.db.session import engine
from app.checkpointer.postgres_saver import CheckpointSchemaError


async def recover(args: argparse.Namespace) -> None:
    url = engine.url
    runtime_overrides = {
        "PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE", "PGSERVICE", "PGSERVICEFILE",
        "PGSYSCONFDIR", "PGTARGETSESSIONATTRS", "PGLOADBALANCEHOSTS", "PGOPTIONS",
    }
    tls_options = {"sslmode", "sslrootcert", "sslcert", "sslkey", "sslcrl", "sslcrldir", "channel_binding"}
    if (url.drivername != "postgresql+psycopg" or (url.host, url.port or 5432, url.database)
            != (args.host, args.port, args.database) or url.query.keys() - tls_options
            or runtime_overrides.intersection(os.environ)):
        raise MaintenanceRefused("configured database target does not match the expected target")
    if args.apply and not (args.workers_stopped and args.resources_stopped):
        raise MaintenanceRefused("apply requires verified worker shutdown and resource termination")

    if args.operation == 'checkpoint-bootstrap':
        if not (args.apply and args.workers_stopped and args.resources_stopped and args.maintenance_stopped):
            raise MaintenanceRefused('checkpoint bootstrap requires explicit offline worker, resource and maintenance shutdown attestation')
        from app.checkpointer.postgres_saver import setup_checkpointer
        from app.documents.ingestion import cleanup_resource
        bootstrap = await setup_checkpointer(offline=True)
        await cleanup_resource(bootstrap.close, 'offline checkpoint bootstrap')
        return

    async with asyncio.timeout(15):
        async with maintenance_lock(exclusive=True, read_only=not args.apply, database=args.database) as lock:
            connection = lock.connection
            if args.apply:
                await connection.execute(text("SET LOCAL lock_timeout = '2s'"))
                await connection.execute(text("SET LOCAL statement_timeout = '5s'"))
                others = await connection.scalar(text("""
                    SELECT EXISTS (
                        SELECT 1 FROM pg_stat_activity
                        WHERE datname = current_database() AND pid <> pg_backend_pid()
                    )
                """))
                if others:
                    raise MaintenanceRefused("other PostgreSQL sessions remain active on the target database")
            async with AsyncSession(bind=connection) as session:
                if args.operation == "execution":
                    await recover_execution(session, args)
                else:
                    await recover_embedding(session, args)
                await session.flush()
            await lock.verify()


async def recover_execution(session, args):
    repo = ThreadRepository()
    scope = {"id": args.thread, "user_id": args.user}
    if args.apply:
        changed = await repo.compare_and_set_status(
            session, **scope, run_id=args.run, expected_status="running", new_status="blocked",
            outcome="outcome_unknown", error_code=INTERRUPTED_EXECUTION,
        )
    else:
        thread = await repo.get_by_id(session, **scope)
        changed = thread is not None and thread.status == "running" and thread.run_id == args.run
    if not changed:
        raise MaintenanceRefused("no eligible running execution matches the exact target")
    if args.apply:
        await reconcile_interrupted_run(session, user_id=args.user, thread_id=args.thread, run_id=args.run)


async def recover_embedding(session, args):
    repo = DocumentRepository()
    upload = await repo.get_upload_by_id(session, id=args.upload, user_id=args.user, lock=args.apply)
    if upload is None or upload.status != "processing" or upload.embedding_run_id != args.attempt:
        raise MaintenanceRefused("no eligible processing embedding matches the exact target")
    if not await repo.interrupted_embedding_is_empty(session, upload, lock=args.apply):
        raise MaintenanceRefused("embedding state is inconsistent; preserve the durable evidence")
    if args.apply:
        upload.status = "failed"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="expected configured database host")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--database", required=True, help="expected configured and server database name")
    parser.add_argument("--apply", action="store_true", help="authorize durable mutation; default is read-only")
    parser.add_argument("--workers-stopped", action="store_true", help="attest all workers were verified stopped")
    parser.add_argument("--resources-stopped", action="store_true", help="attest relevant active resources were verified stopped")
    parser.add_argument('--maintenance-stopped', action='store_true', help='attest all other maintenance/bootstrap actors are stopped and prevented from starting')
    operations = parser.add_subparsers(dest="operation", required=True)
    operations.add_parser('checkpoint-bootstrap', help='offline checkpoint schema initialization; requires operator-controlled exclusion')
    execution = operations.add_parser("execution")
    execution.add_argument("--user", type=UUID, required=True)
    execution.add_argument("--thread", type=UUID, required=True)
    execution.add_argument("--run", type=UUID, required=True)
    embedding = operations.add_parser("embedding")
    embedding.add_argument("--user", type=UUID, required=True)
    embedding.add_argument("--upload", type=UUID, required=True)
    embedding.add_argument("--attempt", type=UUID, required=True)
    args = parser.parse_args()
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        asyncio.run(recover(args))
    except MaintenanceRefused as exc:
        print(f"Recovery refused: {exc}", file=sys.stderr)
        return 1
    except CheckpointSchemaError as exc:
        print(f'Checkpoint bootstrap refused: {exc}', file=sys.stderr)
        return 1
    except Exception:
        print("Recovery outcome unconfirmed; verify durable state using dry-run before any retry.", file=sys.stderr)
        return 1
    result = "applied" if args.apply else "eligible (read-only)"
    print(f"{args.operation} recovery {result}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
