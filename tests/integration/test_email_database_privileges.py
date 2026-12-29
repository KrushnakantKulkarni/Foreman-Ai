import runpy
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.core.email_delivery import require_safe_email_db_role, verify_mailbox
from app.db.models import EmailDeliveryReservation, User


def install_guards(connection):
    path = Path(__file__).resolve().parents[2] / "alembic/versions/b009_email_delivery.py"
    migration = runpy.run_path(str(path))
    with Operations.context(MigrationContext.configure(connection)):
        migration["install_email_ledger_guards"]()


async def assert_db_denies(session, statement, values=None):
    with pytest.raises(DBAPIError):
        async with session.begin_nested():
            await session.execute(text(statement), values)


async def test_runtime_cannot_verify_mailboxes_or_reset_ledger(db_session):
    if not await db_session.scalar(text("SELECT rolcreaterole FROM pg_roles WHERE rolname = current_user")):
        pytest.skip("The disposable test DB admin must be able to create test roles")
    suffix = uuid4().hex[:12]
    runtime = f"b009_runtime_{suffix}"
    operator = f"b009_operator_{suffix}"
    mailbox = "verified@example.com"
    user = User(email=mailbox, password_hash="test-only")
    db_session.add(user)
    await db_session.flush()
    identity = user.id
    conn = await db_session.connection()
    await conn.run_sync(install_guards)
    for command in (
        f"CREATE ROLE {runtime} NOLOGIN",
        f"CREATE ROLE {operator} NOLOGIN",
        f"GRANT USAGE ON SCHEMA public TO {runtime}, {operator}",
        f"GRANT SELECT ON public.users TO {runtime}",
        f"GRANT INSERT (id, email, password_hash, updated_at, created_at) ON public.users TO {runtime}",
        f"GRANT UPDATE (is_demo, demo_expires_at, updated_at) ON public.users TO {runtime}",
        f"GRANT SELECT, INSERT ON public.email_delivery_reservations TO {runtime}",
        f"GRANT UPDATE (dispatch_started_at, outcome, settled_at, provider_message_id) "
        f"ON public.email_delivery_reservations TO {runtime}",
        f"GRANT SELECT (id, email), UPDATE (verified_email, email_verified_at, updated_at) "
        f"ON public.users TO {operator}",
        f"SET LOCAL ROLE {runtime}",
    ):
        await db_session.execute(text(command))

    await require_safe_email_db_role(db_session)
    await assert_db_denies(
        db_session, "UPDATE users SET verified_email=email, email_verified_at=now() WHERE id=:id", {"id": identity},
    )
    await assert_db_denies(
        db_session,
        "INSERT INTO users (id,email,password_hash,verified_email,email_verified_at) "
        "VALUES (:id,'unverified@example.com','fixture','unverified@example.com',now())",
        {"id": uuid4()},
    )
    now = datetime.now(timezone.utc)
    ledger = EmailDeliveryReservation(
        user_id=identity, approval_id=uuid4(), run_id=uuid4(), outcome="uncertain",
        admission_date=now.date(), admitted_at=now,
    )
    db_session.add(ledger)
    await db_session.flush()
    reservation_id = ledger.id
    await assert_db_denies(db_session, "DELETE FROM email_delivery_reservations")
    await assert_db_denies(db_session, "TRUNCATE email_delivery_reservations")
    await assert_db_denies(db_session, "UPDATE email_delivery_reservations SET admission_date=admission_date-1")
    await db_session.execute(text("UPDATE email_delivery_reservations SET dispatch_started_at=clock_timestamp()"))
    await assert_db_denies(db_session, "UPDATE email_delivery_reservations SET dispatch_started_at=NULL")
    await db_session.execute(text(
        "UPDATE email_delivery_reservations SET outcome='provider_accepted', settled_at=clock_timestamp(), "
        "provider_message_id='<accepted@example.com>'"
    ))
    await assert_db_denies(
        db_session,
        "UPDATE email_delivery_reservations SET outcome='uncertain', settled_at=NULL, provider_message_id=NULL",
    )

    late_rejected = EmailDeliveryReservation(
        user_id=uuid4(), approval_id=uuid4(), run_id=uuid4(), outcome="uncertain",
        admission_date=now.date(), admitted_at=now,
    )
    db_session.add(late_rejected)
    await db_session.flush()
    await db_session.execute(text(
        "UPDATE email_delivery_reservations SET outcome='rejected', settled_at=clock_timestamp() WHERE id=:id"
    ), {"id": late_rejected.id})
    await assert_db_denies(
        db_session, "UPDATE email_delivery_reservations SET dispatch_started_at=clock_timestamp() WHERE id=:id",
        {"id": late_rejected.id},
    )

    await db_session.execute(text("RESET ROLE"))
    await db_session.execute(text(f"SET LOCAL ROLE {operator}"))
    assert await verify_mailbox(db_session, identity, mailbox)
    await db_session.execute(text("RESET ROLE"))
    assert await db_session.scalar(select(User.verified_email).where(User.id == identity)) == mailbox
    assert await db_session.scalar(
        select(EmailDeliveryReservation.outcome).where(EmailDeliveryReservation.id == reservation_id)
    ) == "provider_accepted"

    await db_session.execute(text(f"GRANT {operator} TO {runtime} WITH INHERIT FALSE, SET TRUE"))
    await db_session.execute(text(f"SET LOCAL ROLE {runtime}"))
    with pytest.raises(HTTPException) as misconfigured:
        await require_safe_email_db_role(db_session)
    assert misconfigured.value.detail["code"] == "email_delivery_disabled"
    await db_session.execute(text("RESET ROLE"))
    # The fixture owns this disposable transaction. Roll back the temporary
    # roles, grants and guards so subsequent tests start with the baseline schema.
    await db_session.rollback()
