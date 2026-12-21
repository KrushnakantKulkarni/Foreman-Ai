from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import FeatureFlag


async def require_invokes_enabled(session: AsyncSession):
    try:
        enabled = await session.scalar(
            select(FeatureFlag.enabled).where(
                FeatureFlag.name == "INVOKES_ENABLED"
            )
        )
    except SQLAlchemyError:
        raise HTTPException(
            status_code=503,
            detail={"code": "feature_flags_unavailable"},
        ) from None

    if enabled is None:
        raise HTTPException(
            status_code=503,
            detail={"code": "feature_flags_unavailable"},
        )

    if enabled is not True:
        raise HTTPException(
            status_code=503,
            detail={"code": "invokes_disabled"},
        )
