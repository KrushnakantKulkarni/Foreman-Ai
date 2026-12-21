import uuid

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import User
from app.db.session import get_session
from jose import ExpiredSignatureError, JWTError

from app.auth.tokens import decode_access_token


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"code": "invalid_token"},
        headers={"WWW-Authenticate": "Bearer"},
    )


async def get_current_user(
    authorization: str | None = Header(
        default=None,
        alias="Authorization",
    ),
) -> uuid.UUID:
    if not authorization:
        raise _unauthorized()

    scheme, separator, token = authorization.partition(" ")

    if (
        not separator
        or scheme.lower() != "bearer"
        or not token.strip()
    ):
        raise _unauthorized()

    try:
        payload = decode_access_token(token.strip())

        sub = payload.get("sub")
        if not isinstance(sub, str):
            raise ValueError("Token sub claim must be a string")

        return uuid.UUID(sub)

    except ExpiredSignatureError:
        raise _unauthorized()
    except JWTError:
        raise _unauthorized()
    except ValueError:
        raise _unauthorized()

async def require_owner(
    current_user: uuid.UUID = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> uuid.UUID:
    is_owner = await session.scalar(
        select(User.is_owner).where(
            User.id == current_user
        )
    )

    if is_owner is not True:
        raise HTTPException(
            status_code=403,
            detail={"code": "owner_required"},
        )

    return current_user
