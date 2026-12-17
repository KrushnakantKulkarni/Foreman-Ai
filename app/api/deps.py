import uuid

from fastapi import Header, HTTPException, status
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