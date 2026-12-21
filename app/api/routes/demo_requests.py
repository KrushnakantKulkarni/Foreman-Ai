from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from app.api.deps import require_owner
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limiter import (
    client_identity,
    enforce_rate_limit,
)
from app.db.demo_repository import (
    create_demo_request,
    list_pending_requests,
    decide_demo_request,
)
from app.db.session import get_session


router = APIRouter(
    prefix="/demo-requests",
    tags=["demo-requests"],
)


class DemoRequestInput(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
    )

    email: EmailStr = Field(max_length=255)
    name: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=1, max_length=1000)


@router.post("", status_code=202)
async def submit_demo_request(
    payload: DemoRequestInput,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    await enforce_rate_limit(
        "demo-request",
        client_identity(request),
        limit=3,
    )

    await create_demo_request(
        session,
        email=str(payload.email),
        name=payload.name,
        reason=payload.reason,
    )

    return {"status": "accepted"}


@router.get("")
async def get_pending_demo_requests(
    owner_id: UUID = Depends(require_owner),
    session: AsyncSession = Depends(get_session),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=10000),
):
    records = await list_pending_requests(
        session, limit=limit, offset=offset
    )

    return [
        {
            "id": str(record.id),
            "email": record.email,
            "name": record.name,
            "reason": record.reason,
            "status": record.status,
            "created_at": record.created_at,
        }
        for record in records
    ]


async def _decide(
    session: AsyncSession,
    request_id: UUID,
    owner_id: UUID,
    approve: bool,
):
    result = await decide_demo_request(
        session,
        request_id=request_id,
        owner_id=owner_id,
        approve=approve,
    )

    errors = {
        "owner_required": 403,
        "demo_request_not_found": 404,
        "demo_request_already_decided": 409,
        "demo_account_not_found": 409,
    }

    if result in errors:
        await session.rollback()

        raise HTTPException(
            status_code=errors[result],
            detail={"code": result},
        )

    return {
        "id": str(request_id),
        "status": result,
    }


@router.post("/{request_id}/approve")
async def approve_demo_request(
    request_id: UUID,
    owner_id: UUID = Depends(require_owner),
    session: AsyncSession = Depends(get_session),
):
    return await _decide(
        session, request_id, owner_id, True
    )


@router.post("/{request_id}/deny")
async def deny_demo_request(
    request_id: UUID,
    owner_id: UUID = Depends(require_owner),
    session: AsyncSession = Depends(get_session),
):
    return await _decide(
        session, request_id, owner_id, False
    )
