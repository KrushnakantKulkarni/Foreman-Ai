"""Opt-in pytest diagnostics. Backend identifiers never leave process memory."""
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
import json
import math
import os
from pathlib import Path
import time
import weakref


OWNERS = frozenset(("fixture", "application_pool", "maintenance", "checkpoint", "server_background", "unknown"))
BACKENDS = frozenset(("client backend", "autovacuum worker", "autovacuum launcher", "parallel worker",
    "logical replication launcher", "logical replication worker", "background writer", "checkpointer",
    "archiver", "standalone backend", "startup", "walreceiver", "walsender", "walwriter", "unknown"))
STATES = frozenset(("active", "idle", "idle in transaction", "idle in transaction (aborted)",
    "fastpath function call", "disabled", "starting", "unknown"))
WAITS = frozenset(("Activity", "BufferPin", "Client", "Extension", "IO", "IPC", "Lock", "LWLock", "Timeout", "none", "unknown"))
AGES = frozenset(("lt_1s", "1_5s", "5_30s", "30_120s", "ge_120s", "unknown"))
FLAGS = ("lifecycle_known", "driver_status_known", "synchronous_driver", "created", "checked_out", "pool_checked_in", "close_started", "close_completed", "driver_closed")
OUT = Path("/tmp/b010-session-diagnostics.jsonl")
PREDICATE = "WHERE datname=current_database() AND pid<>pg_backend_pid()"
GUARD_QUERY = "SELECT EXISTS(SELECT 1 FROM pg_stat_activity " + PREDICATE + ") AS others"
SNAPSHOT_QUERY = """
WITH b010_offending AS MATERIALIZED (
    SELECT pid, backend_type, state, wait_event_type,
        EXTRACT(EPOCH FROM (clock_timestamp()-backend_start)) AS backend_age,
        EXTRACT(EPOCH FROM (clock_timestamp()-xact_start)) AS transaction_age
    FROM pg_stat_activity
    """ + PREDICATE + """
)
SELECT EXISTS(SELECT 1 FROM b010_offending) AS others,
    COALESCE((SELECT json_agg(b010_offending) FROM b010_offending), '[]'::json) AS b010_snapshot
"""
_ordinal = 0
_source = ContextVar("b010_diagnostic_source", default="checkpoint")
_engines = weakref.WeakKeyDictionary()
_by_backend = {}
_connections = []
_installed = False
_write_failed = False
_guard_snapshots = 0


def bucket(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return "unknown"
    return next((label for maximum, label in ((1, "lt_1s"), (5, "1_5s"), (30, "5_30s"), (120, "30_120s"))
                 if value < maximum), "ge_120s")


def validate_record(record):
    """Validate the complete public schema, including every nested value."""
    def number(value):
        if type(value) is not int or not 0 <= value <= 1000000:
            raise ValueError("Invalid diagnostic count")

    if not isinstance(record, dict):
        raise ValueError("Invalid diagnostic record")
    number(record.get("test_ordinal"))
    if record.get("kind") == "bootstrap_refusal":
        if set(record) != {"kind", "test_ordinal", "source_category", "count", "sessions"}:
            raise ValueError("Invalid diagnostic fields")
        if record["source_category"] not in OWNERS:
            raise ValueError("Invalid source category")
        number(record["count"])
        if not isinstance(record["sessions"], list) or len(record["sessions"]) > 1024:
            raise ValueError("Invalid session groups")
        expected = {"backend_type", "state", "wait_category", "owner_category", "source_category",
                    "owner_test_ordinal", "age_bucket", "transaction_age_bucket", "driver_age_bucket", "count", *FLAGS}
        for item in record["sessions"]:
            if not isinstance(item, dict) or set(item) != expected:
                raise ValueError("Invalid session fields")
            for key, allowed in (("backend_type", BACKENDS), ("state", STATES), ("wait_category", WAITS),
                    ("owner_category", OWNERS), ("source_category", OWNERS), ("age_bucket", AGES),
                    ("transaction_age_bucket", AGES), ("driver_age_bucket", AGES)):
                if item[key] not in allowed:
                    raise ValueError("Invalid diagnostic category")
            number(item["owner_test_ordinal"])
            number(item["count"])
            if not all(type(item[key]) is bool for key in FLAGS):
                raise ValueError("Invalid lifecycle flags")
        if sum(item["count"] for item in record["sessions"]) != record["count"]:
            raise ValueError("Diagnostic counts disagree")
    elif record.get("kind") == "lifecycle_summary":
        if set(record) != {"kind", "test_ordinal", "owners", "diagnostic_write_failed", "guard_snapshot_count"} or type(record["diagnostic_write_failed"]) is not bool:
            raise ValueError("Invalid lifecycle summary")
        number(record["guard_snapshot_count"])
        if not isinstance(record["owners"], list) or len(record["owners"]) > len(OWNERS):
            raise ValueError("Invalid owner groups")
        for item in record["owners"]:
            if set(item) != {"owner_category", "created_count", "close_completed_count", "pool_checkin_count", "closure_unconfirmed_count"} or item["owner_category"] not in OWNERS:
                raise ValueError("Invalid owner summary")
            for key in ("created_count", "close_completed_count", "pool_checkin_count", "closure_unconfirmed_count"):
                number(item[key])
    else:
        raise ValueError("Invalid diagnostic kind")
    return record


def _emit(record):
    global _write_failed
    try:
        validate_record(record)
        with OUT.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record) + "\n")
    except Exception:
        _write_failed = True  # Observation must never change the guard's refusal.


def _observe(action, *args):
    global _write_failed
    try:
        return action(*args)
    except Exception:
        _write_failed = True
        return None


def _track(connection):
    state = getattr(connection, "_b010_lifecycle", None)
    if state is None:
        state = {"owner": "unknown", "source": "unknown", "test": _ordinal, "born": time.monotonic(),
                 "driver_ref": weakref.ref(connection),
                 "synchronous_driver": False,
                 "created": True, "checked_out": False, "pool_checked_in": False,
                 "close_started": False, "close_completed": False, "driver_closed": False, "checkins": 0}
        connection._b010_lifecycle = state
        _by_backend[connection.info.backend_pid] = state
        _connections.append(state)
    return state


def _checkin(state):
    state["checked_out"] = False
    state["pool_checked_in"] = True
    state["checkins"] += 1


async def _observe_close(connection, original_close):
    state = _observe(_track, connection)
    if state:
        state["close_started"] = True
    try:
        result = await original_close(connection)
    except BaseException:
        if state:
            _observe(lambda: state.update(driver_closed=bool(connection.closed)))
        raise
    if state:
        _observe(lambda: state.update(driver_closed=bool(connection.closed), close_completed=bool(connection.closed)))
    return result


def _observe_sync_close(connection, original_close):
    state = _observe(_track, connection)
    if state:
        state["close_started"] = True
    try:
        result = original_close(connection)
    except BaseException:
        if state:
            _observe(lambda: state.update(driver_closed=bool(connection.closed)))
        raise
    if state:
        _observe(lambda: state.update(driver_closed=bool(connection.closed), close_completed=bool(connection.closed)))
    return result


def _snapshot(rows):
    groups = Counter()
    for row in rows:
        backend = row.get("backend_type") if row.get("backend_type") in BACKENDS else "unknown"
        state = _by_backend.get(row.get("pid")) if backend == "client backend" else None
        background = backend not in ("client backend", "unknown")
        driver = state["driver_ref"]() if state else None
        status_known = driver is not None or bool(state and state["driver_closed"])
        closed = bool(driver.closed) if driver is not None else bool(state and state["driver_closed"])
        item = {
            "backend_type": backend,
            "state": row.get("state") if row.get("state") in STATES else "unknown",
            "wait_category": (row.get("wait_event_type") or "none") if (row.get("wait_event_type") or "none") in WAITS else "unknown",
            "owner_category": "server_background" if background else state["owner"] if state else "unknown",
            "source_category": "server_background" if background else state["source"] if state else "unknown",
            "owner_test_ordinal": state["test"] if state else 0,
            "age_bucket": bucket(row.get("backend_age")),
            "transaction_age_bucket": bucket(row.get("transaction_age")),
            "driver_age_bucket": bucket(time.monotonic() - state["born"]) if state else "unknown",
            "lifecycle_known": state is not None,
            "driver_status_known": status_known,
            **{key: bool(state[key]) if state else False for key in FLAGS
               if key not in ("lifecycle_known", "driver_status_known", "driver_closed")},
            "driver_closed": closed,
        }
        groups[tuple(sorted(item.items()))] += 1
    _emit({"kind": "bootstrap_refusal", "test_ordinal": _ordinal, "source_category": _source.get(),
           "count": len(rows), "sessions": [{**dict(key), "count": count} for key, count in groups.items()]})


def _consume(row):
    global _guard_snapshots
    if isinstance(row, dict) and "b010_snapshot" in row:
        _guard_snapshots += 1
        rows = row.pop("b010_snapshot")
        if row["others"]:
            try:
                _snapshot(rows)
            except Exception:
                global _write_failed
                _write_failed = True
    return row


def begin_test():
    global _ordinal
    _ordinal += 1


@contextmanager
def fixture_source():
    token = _source.set("fixture")
    try:
        yield
    finally:
        _source.reset(token)


def wrap_engine_factory(original, owner):
    if owner not in OWNERS:
        raise ValueError("Invalid engine owner")
    def create(*args, **kwargs):
        engine = original(*args, **kwargs)
        _engines[engine.sync_engine] = owner
        return engine
    return create


def install(application_engine):
    """Called only from conftest's explicit disposable qualification opt-in."""
    global _installed
    if _installed:
        return
    if os.environ.get("B010_SESSION_DIAGNOSTICS") != "1" or os.environ.get("B010_DISPOSABLE_REDIS") != "1":
        raise RuntimeError("Session diagnostics require disposable qualification opt-in")
    import psycopg
    from psycopg import AsyncConnection, AsyncCursor, Connection
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    from app.checkpointer import postgres_saver
    from app.core import maintenance

    class SnapshotCursor(AsyncCursor):
        async def fetchone(self):
            return _consume(await super().fetchone())

    class SnapshotConnection(AsyncConnection):
        async def execute(self, query, *args, **kwargs):
            if isinstance(query, str) and " ".join(query.split()) == GUARD_QUERY:
                query = SNAPSHOT_QUERY
            return await super().execute(query, *args, **kwargs)

    original_connect = AsyncConnection.connect.__func__
    original_close = AsyncConnection.close
    original_sync_connect = Connection.connect.__func__
    original_sync_close = Connection.close
    sync_alias_matches = (getattr(psycopg.connect, "__self__", None) is Connection
                          and getattr(psycopg.connect, "__func__", None) is original_sync_connect)

    async def connect(cls, *args, **kwargs):
        checkpoint = issubclass(cls, SnapshotConnection)
        if checkpoint:
            kwargs.setdefault("cursor_factory", SnapshotCursor)
        connection = await original_connect(cls, *args, **kwargs)
        state = _observe(_track, connection)
        if checkpoint and state:
            state.update(owner="checkpoint", source=_source.get())
        return connection

    async def close(connection):
        return await _observe_close(connection, original_close)

    def sync_connect(cls, *args, **kwargs):
        connection = original_sync_connect(cls, *args, **kwargs)
        state = _observe(_track, connection)
        if state:
            state["synchronous_driver"] = True
        return connection

    def sync_close(connection):
        return _observe_sync_close(connection, original_sync_close)

    def state_for(dbapi):
        driver = getattr(dbapi, "driver_connection", dbapi)
        return _track(driver) if isinstance(driver, (AsyncConnection, Connection)) else None

    def checkout(dbapi, record, proxy):
        state = state_for(dbapi)
        if state:
            state["checked_out"] = True

    def checkin(dbapi, record):
        state = state_for(dbapi)
        if state:
            _checkin(state)

    def engine_connect(connection):
        driver = connection.connection.driver_connection
        if isinstance(driver, (AsyncConnection, Connection)):
            state = _track(driver)
            owner = _engines.get(connection.engine, "unknown")
            state.update(owner=owner, source=owner)

    _engines[application_engine.sync_engine] = "application_pool"
    maintenance.create_async_engine = wrap_engine_factory(maintenance.create_async_engine, "maintenance")
    AsyncConnection.connect = classmethod(connect)
    AsyncConnection.close = close
    Connection.connect = classmethod(sync_connect)
    Connection.close = sync_close
    if sync_alias_matches:
        psycopg.connect = Connection.connect
    postgres_saver.AsyncConnection = SnapshotConnection
    event.listen(Engine, "checkout", lambda *args: _observe(checkout, *args))
    event.listen(Engine, "checkin", lambda *args: _observe(checkin, *args))
    event.listen(Engine, "engine_connect", lambda *args: _observe(engine_connect, *args))
    _installed = True


def finish():
    _emit({"kind": "lifecycle_summary", "test_ordinal": _ordinal, "diagnostic_write_failed": _write_failed,
        "guard_snapshot_count": _guard_snapshots,
        "owners": [{"owner_category": owner, "created_count": len(states),
                    "close_completed_count": sum(s["close_completed"] for s in states),
                    "pool_checkin_count": sum(s["checkins"] for s in states),
                    "closure_unconfirmed_count": sum(not s["close_completed"] for s in states)}
                   for owner in sorted(OWNERS) if (states := [s for s in _connections if s["owner"] == owner])]})


def self_check():
    """Synthetic cursor/lifecycle checks; never opens a database connection."""
    import asyncio
    from types import SimpleNamespace
    global _ordinal, _emit, _guard_snapshots
    records = []
    original_emit = _emit
    try:
        _emit = lambda record: records.append(validate_record(record))
        _ordinal = 2
        class Driver:
            info = SimpleNamespace(backend_pid=987654321)
            closed = False
        driver = Driver()
        state = _track(driver)
        state.update(owner="fixture", source="fixture", checked_out=True)
        _checkin(state)
        assert state["pool_checked_in"] and not state["close_completed"]
        calls = []
        async def closed(connection):
            calls.append("close")
            connection.closed = True
        asyncio.run(_observe_close(driver, closed))
        assert calls == ["close"] and state["close_completed"] and state["driver_closed"]
        driver.closed = False
        state["synchronous_driver"] = True
        def sync_closed(connection):
            calls.append("sync_close")
            connection.closed = True
            return "original result"
        assert _observe_sync_close(driver, sync_closed) == "original result"
        assert calls == ["close", "sync_close"] and state["close_completed"]
        row = {"others": True, "b010_snapshot": [{"pid": 987654321, "backend_type": "client backend",
            "state": "idle", "wait_event_type": "Client", "backend_age": 0.1, "transaction_age": None,
            "private": "DO_NOT_PUBLISH"}]}
        assert _consume(row) == {"others": True}
        assert _consume({"others": False, "b010_snapshot": []}) == {"others": False}
        _snapshot([{"pid": 123456789, "backend_type": "autovacuum worker", "state": "DO_NOT_PUBLISH"}])
        finish()
        rendered = json.dumps(records)
        assert all(token not in rendered for token in ("987654321", "123456789", "DO_NOT_PUBLISH", '"pid"'))
        assert records[0]["sessions"][0]["close_completed"]
        assert records[1]["sessions"][0]["owner_category"] == "server_background"
        assert SNAPSHOT_QUERY.count(PREDICATE) == 1 and "MATERIALIZED" in SNAPSHOT_QUERY
        bad = dict(records[0], pid=1)
        try:
            validate_record(bad)
        except ValueError:
            pass
        else:
            raise AssertionError("Private diagnostic field accepted")
    finally:
        _emit = original_emit
        _ordinal = 0
        _guard_snapshots = 0
        _by_backend.clear()
        _connections.clear()
    print("B010 session diagnostic self-check passed; no database connections opened")
