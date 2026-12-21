from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import User


async def require_demo_access(
    session: AsyncSession,
    user_id: UUID,
) -> None:
    result = await session.execute(
        select(
            User.is_owner,
            User.is_demo,
            User.demo_expires_at,
        ).where(User.id == user_id)
    )

    access = result.one_or_none()

    if access is None:
        raise HTTPException(
            status_code=403,
            detail={"code": "demo_required"},
        )

    if access.is_owner:
        return

    if not access.is_demo:
        raise HTTPException(
            status_code=403,
            detail={"code": "demo_required"},
        )

    if (
        access.demo_expires_at is None
        or access.demo_expires_at <= datetime.now(timezone.utc)
    ):
        raise HTTPException(
            status_code=403,
            detail={"code": "demo_expired"},
        )
