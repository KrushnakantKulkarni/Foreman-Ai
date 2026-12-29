from datetime import timezone
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import is_single_mailbox, settings
from app.core.feature_flags import require_invokes_enabled
from app.db.models import EmailDeliveryReservation, User
from app.db.session import AsyncSessionLocal, managed_session
from app.documents.ingestion import require_resource_capacity
from app.tools.email_tool import MailgunResult, send_mailgun_email

EmailMode = Literal["simulated", "real"]
EmailOutcome = Literal["simulated", "provider_accepted", "rejected", "uncertain"]
DAILY_EMAIL_LIMIT = 3
# A dedicated two-integer PostgreSQL advisory lock namespace for email admission.
EMAIL_ADMISSION_LOCK = (19009, 1)


def validate_real_email(arguments: dict) -> None:
    if (
        not isinstance(arguments, dict)
        or set(arguments) != {"to", "subject", "body"}
        or any(not isinstance(value, str) or not value.strip() for value in arguments.values())
    ):
        raise HTTPException(422, detail={"code": "email_invalid_payload"})

    to, subject, body = arguments["to"], arguments["subject"], arguments["body"]
    if (
        not is_single_mailbox(to)
        or len(subject) > 200 or not subject.isprintable()
        or len(body) > 4000
        or any(not char.isprintable() and char not in "\n\r\t" for char in body)
    ):
        raise HTTPException(422, detail={"code": "email_invalid_payload"})


async def verify_mailbox(session: AsyncSession, user_id: UUID, email: str) -> bool:
    """Bind an operator-confirmed mailbox to the account's exact current email."""
    if not is_single_mailbox(email):
        return False

    result = await session.execute(
        update(User)
        .where(User.id == user_id, User.email == email)
        .values(verified_email=email, email_verified_at=func.clock_timestamp())
        .returning(User.id)
    )
    return result.scalar_one_or_none() is not None


async def require_safe_email_db_role(session: AsyncSession) -> None:
    """Refuse real dispatch under a role that can bypass the ledger or mailbox policy."""
    privileged = await session.scalar(text("""
        SELECT EXISTS (
            SELECT 1 FROM pg_roles AS role
            WHERE (role.rolname = current_user OR pg_has_role(role.oid, 'SET'))
              AND (
                  has_column_privilege(role.oid, 'public.users', 'verified_email', 'INSERT, UPDATE')
                  OR has_column_privilege(role.oid, 'public.users', 'email_verified_at', 'INSERT, UPDATE')
                  OR has_table_privilege(role.oid, 'public.users', 'TRIGGER')
                  OR has_table_privilege(role.oid, 'public.email_delivery_reservations', 'DELETE, TRUNCATE, TRIGGER')
                  OR has_parameter_privilege(role.oid, 'session_replication_role', 'SET')
                  OR EXISTS (
                      SELECT 1 FROM pg_class
                      WHERE oid IN ('public.users'::regclass, 'public.email_delivery_reservations'::regclass)
                        AND pg_has_role(role.oid, relowner, 'MEMBER')
                  )
              )
        )
    """))
    if privileged is not False:
        raise HTTPException(503, detail={"code": "email_delivery_disabled"})


async def require_real_email_recipient(session: AsyncSession, user_id: UUID, to: str) -> str:
    if settings.email_delivery_mode != "real":
        raise HTTPException(503, detail={"code": "email_delivery_disabled"})
    await require_invokes_enabled(session)
    await require_safe_email_db_role(session)

    record = (await session.execute(
        select(User.email, User.verified_email, User.email_verified_at, User.is_demo, User.demo_expires_at)
        .where(User.id == user_id)
        .with_for_update(read=True)
    )).one_or_none()
    now = await session.scalar(select(func.clock_timestamp()))
    if record is None or not record.is_demo or record.demo_expires_at is None or record.demo_expires_at <= now:
        raise HTTPException(403, detail={"code": "email_demo_required"})
    if record.email_verified_at is None or not (
        to == record.email == record.verified_email and to in settings.email_recipient_allowlist
    ):
        raise HTTPException(403, detail={"code": "email_recipient_not_authorized"})
    return record.email


async def reserve_email(
    session: AsyncSession, *, user_id: UUID, approval_id: UUID, run_id: UUID, arguments: dict,
) -> UUID:
    """Reserve quota in the caller's approval transaction."""
    validate_real_email(arguments)
    # The default READ COMMITTED isolation gives each query a fresh snapshot
    # after waiting for the previous admission transaction to commit.
    await session.execute(select(func.pg_advisory_xact_lock(*EMAIL_ADMISSION_LOCK)))
    await require_real_email_recipient(session, user_id, arguments["to"])
    ledger = EmailDeliveryReservation
    duplicate = await session.scalar(
        select(ledger.id).where(or_(ledger.user_id == user_id, ledger.approval_id == approval_id)).limit(1)
    )
    if duplicate is not None:
        raise HTTPException(409, detail={"code": "email_user_quota_exhausted"})

    now = await session.scalar(select(func.clock_timestamp()))
    day = now.astimezone(timezone.utc).date()
    count = await session.scalar(select(func.count()).select_from(ledger).where(ledger.admission_date == day))
    if count >= DAILY_EMAIL_LIMIT:
        raise HTTPException(429, detail={"code": "email_daily_quota_exhausted"})

    row = ledger(
        user_id=user_id, approval_id=approval_id, run_id=run_id,
        admission_date=day, admitted_at=now, outcome="uncertain",
    )
    session.add(row)
    await session.flush()
    return row.id


async def _settle_email(reservation_id: UUID, result: MailgunResult) -> None:
    async with managed_session(AsyncSessionLocal(), commit=True) as session:
        row = await session.execute(
            update(EmailDeliveryReservation)
            .where(
                EmailDeliveryReservation.id == reservation_id,
                EmailDeliveryReservation.outcome == "uncertain",
                EmailDeliveryReservation.settled_at.is_(None),
            )
            .values(
                outcome=result.outcome, settled_at=func.clock_timestamp(),
                provider_message_id=result.message_id,
            )
        )
        if row.rowcount != 1:
            raise RuntimeError("Email reservation settlement conflict")


async def deliver_reserved_email(
    *, reservation_id: UUID, user_id: UUID, to: str, subject: str, body: str,
) -> dict[str, str]:
    """Claim dispatch durably, release locks and make one provider call."""
    ledger = EmailDeliveryReservation
    # Only a committed row may be dispatched. A second caller, or an ambiguous
    # dispatch-claim commit, cannot reopen the reservation.
    async with managed_session(AsyncSessionLocal(), commit=True) as session:
        reservation = await session.scalar(
            select(ledger).where(
                ledger.id == reservation_id, ledger.user_id == user_id,
                ledger.dispatch_started_at.is_(None), ledger.settled_at.is_(None),
                ledger.outcome == "uncertain",
            ).with_for_update()
        )
        if reservation is None:
            raise HTTPException(502, detail={"code": "email_delivery_uncertain"})
        try:
            recipient = await require_real_email_recipient(session, user_id, to)
        except HTTPException:
            # Authorization refused before any network I/O. Complete the
            # approved action as rejected and leave its allowance consumed.
            await session.execute(
                update(ledger).where(ledger.id == reservation_id)
                .values(outcome="rejected", settled_at=func.clock_timestamp())
            )
            return {"status": "rejected"}

        reservation.dispatch_started_at = await session.scalar(select(func.clock_timestamp()))

    # Close and commit first so database locks never span this request.
    require_resource_capacity()
    result = await send_mailgun_email(to=recipient, subject=subject, body=body)
    await _settle_email(reservation_id, result)
    return {"status": result.outcome}


async def read_email_outcomes(
    session: AsyncSession, user_id: UUID, approval_ids: list[UUID],
) -> dict[UUID, EmailOutcome]:
    if not approval_ids:
        return {}
    ledger = EmailDeliveryReservation
    rows = await session.execute(
        select(ledger.approval_id, ledger.outcome)
        .where(ledger.user_id == user_id, ledger.approval_id.in_(approval_ids))
    )
    return dict(rows.all())
