from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DemoRequest, User


async def create_demo_request(
    session: AsyncSession,
    *,
    email: str,
    name: str,
    reason: str,
) -> UUID | None:
    statement = (
        insert(DemoRequest)
        .values(
            email=email,
            name=name,
            reason=reason,
            status="pending",
        )
        .on_conflict_do_nothing(
            index_elements=[DemoRequest.email],
            index_where=text("status = 'pending'"),
        )
        .returning(DemoRequest.id)
    )

    result = await session.execute(statement)
    request_id = result.scalar_one_or_none()

    await session.commit()

    return request_id


async def list_pending_requests(
    session: AsyncSession,
    *,
    limit: int = 50,
    offset: int = 0,
) -> list[DemoRequest]:
    result = await session.scalars(
        select(DemoRequest)
        .where(DemoRequest.status == "pending")
        .order_by(DemoRequest.created_at, DemoRequest.id)
        .limit(limit)
        .offset(offset)
    )

    return list(result.all())


async def decide_demo_request(
    session: AsyncSession,
    *,
    request_id: UUID,
    owner_id: UUID,
    approve: bool,
) -> str:
    owner = await session.scalar(
        select(User)
        .where(User.id == owner_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    if owner is None or not owner.is_owner:
        return "owner_required"

    record = await session.scalar(
        select(DemoRequest)
        .where(DemoRequest.id == request_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    if record is None:
        return "demo_request_not_found"

    if record.status != "pending":
        return "demo_request_already_decided"

    now = datetime.now(timezone.utc)

    if approve:
        user = await session.scalar(
            select(User)
            .where(User.email == record.email)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

        if user is None:
            return "demo_account_not_found"

        user.is_demo = True
        user.demo_expires_at = now + timedelta(hours=24)

    record.status = "approved" if approve else "denied"
    record.decided_at = now
    record.decided_by = owner_id

    result = record.status

    await session.commit()

    return result
