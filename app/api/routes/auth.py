from uuid import UUID

from app.api.deps import get_current_user
from app.auth.sessions import logout_session

from pydantic import ConfigDict
from pydantic import field_validator
import secrets
from datetime import datetime, timedelta, timezone
from math import ceil

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.middleware import CSRF_COOKIE_NAME, CSRF_HEADER_NAME
from app.auth.passwords import DUMMY_HASH, get_password_hash, verify_password
from app.auth.sessions import (
    REFRESH_TOKEN_EXPIRE_DAYS,
    consume_session,
    create_session,
    revoke_session,
)
from app.auth.tokens import create_access_token
from app.db.models import LoginAttempt, User
from app.db.repository import UserRepository
from app.db.session import get_session
from app.core.rate_limiter import client_identity, enforce_rate_limit

# Initialize the repository choke point
user_repo = UserRepository()

# ─────────────────────────────────────────────────────────────
# Request Schemas
# ─────────────────────────────────────────────────────────────

class LoginRequest(BaseModel):
    email: EmailStr = Field(max_length=255)
    password: str = Field(min_length=1, max_length=72)

    @field_validator("password")
    @classmethod
    def validate_password_bytes(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 72:
            raise ValueError("Password exceeds byte limit")
        return value


# ─────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────

LOCKOUT_MAX_FAILURES = 5
LOCKOUT_WINDOW_MINUTES = 15
CSRF_TOKEN_BYTES = 32
REFRESH_COOKIE_NAME = "refresh_token"

router = APIRouter(prefix="/auth", tags=["auth"])

# ─────────────────────────────────────────────────────────────
# POST /auth/login
# ─────────────────────────────────────────────────────────────

@router.post("/login", status_code=status.HTTP_200_OK)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
):
    await enforce_rate_limit(
        "login", client_identity(request), limit=5
    )

    now = datetime.now(timezone.utc)
    lockout_window = now - timedelta(minutes=LOCKOUT_WINDOW_MINUTES)
    client_ip = request.client.host if request.client else None

    # ── STEP 1: Lockout check (runs BEFORE touching the User row) ──────────
    lockout_result = await session.execute(
        select(
            func.count(LoginAttempt.id),
            func.min(LoginAttempt.created_at),
        ).where(
            LoginAttempt.email == str(payload.email),
            LoginAttempt.success.is_(False),
            LoginAttempt.created_at >= lockout_window,
        )
    )
    failed_count, oldest_failure = lockout_result.one()

    if failed_count >= LOCKOUT_MAX_FAILURES and oldest_failure is not None:
        retry_after = max(
            1,
            ceil(
                (
                    oldest_failure + timedelta(minutes=LOCKOUT_WINDOW_MINUTES) - now
                ).total_seconds()
            ),
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "account_locked"},
            headers={"Retry-After": str(retry_after)},
        )
        

    # ── STEP 2: Look up user ───────────────────────────────────────────────
    user = await user_repo.get_user_by_email(session, email=str(payload.email))

    # ── STEP 3: Verify password (always run bcrypt to prevent timing attacks) ─
    password_hash = user.password_hash if user is not None else DUMMY_HASH
    password_valid = verify_password(payload.password, password_hash)

    # ── STEP 4: Unified failure path ───────────────────────────────────────
    if user is None or not password_valid:
        session.add(
            LoginAttempt(
                email=str(payload.email),
                ip=client_ip,
                success=False,
            )
        )
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "invalid_credentials"},
        )

    # ── STEP 5: Issue tokens ───────────────────────────────────────────────
    access_token = create_access_token(user.id)
    refresh_token, _auth_session = await create_session(
        session,
        user_id=user.id,
        user_agent=request.headers.get("user-agent"),
        ip=client_ip,
    )

    # ── STEP 6: CSRF double-submit token ───────────────────────────────────
    csrf_token = secrets.token_urlsafe(CSRF_TOKEN_BYTES)

    # ── STEP 7: Record success attempt ─────────────────────────────────────
    session.add(
        LoginAttempt(
            email=str(payload.email),
            ip=client_ip,
            success=True,
        )
    )
    await session.commit()

    # ── STEP 8: Set cookies ────────────────────────────────────────────────
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=refresh_token,
        max_age=REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60 * 60,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/auth",
    )
    response.delete_cookie(
        key=CSRF_COOKIE_NAME,
        path="/auth",
        secure=True,
        samesite="lax",
    )

    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        httponly=False,  # JS must read this for double-submit
        secure=True,
        samesite="lax",
        path="/",
        # No max_age = session cookie (expires when browser closes)
    )

    # ── STEP 9: Return access token in body ────────────────────────────────
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": 900,  # 15 minutes in seconds
    }

# ─────────────────────────────────────────────────────────────
# POST /auth/refresh (Token Rotation)
# ─────────────────────────────────────────────────────────────

@router.post("/refresh", status_code=status.HTTP_200_OK)
async def refresh(
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
):
    raw_refresh_token = request.cookies.get(REFRESH_COOKIE_NAME)

    if not raw_refresh_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "invalid_credentials"},
        )

    consumed_session = await consume_session(
        session,
        raw_token=raw_refresh_token,
    )

    if consumed_session is None:
        # CRITICAL: consume_session may have called revoke_family() 
        # which did a flush(). We must commit to persist the family revocation.
        await session.commit()

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "invalid_credentials"},
        )

    client_ip = request.client.host if request.client else None

    # 1. Create the new rotated session (same family_id, parent_id points to old session)
    new_refresh_token, _new_session = await create_session(
        session,
        user_id=consumed_session.user_id,
        family_id=consumed_session.family_id,
        parent_id=consumed_session.id,
        user_agent=request.headers.get("user-agent"),
        ip=client_ip,
    )

    # 2. Revoke the old session
    await revoke_session(
        session,
        session_id=consumed_session.id,
        reason="rotation",
    )

    # 3. Generate new tokens
    access_token = create_access_token(consumed_session.user_id)
    new_csrf_token = secrets.token_urlsafe(CSRF_TOKEN_BYTES)

    # 4. Commit the transaction (saves new session, revoked old session)
    await session.commit()

    # 5. Set new cookies
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=new_refresh_token,
        max_age=REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60 * 60,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/auth",
    )

    response.delete_cookie(
        key=CSRF_COOKIE_NAME,
        path="/auth",
        secure=True,
        samesite="lax",
    )

    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=new_csrf_token,
        httponly=False,
        secure=True,
        samesite="lax",
        path="/",
    )

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": 900,
    }


# ─────────────────────────────────────────────────────────────
# POST /auth/register
# ─────────────────────────────────────────────────────────────

class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr = Field(max_length=255)
    password: str = Field(min_length=12, max_length=72)

    @field_validator("password")
    @classmethod
    def validate_password_bytes(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 72:
            raise ValueError("Password exceeds byte limit")
        return value



@router.post("/register", status_code=status.HTTP_201_CREATED)
async def register(
    payload: RegisterRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    await enforce_rate_limit(
        "register", client_identity(request), limit=3
    )

    # 1. Check if user already exists
    result = await session.execute(select(User).where(User.email == payload.email))
    if result.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "email_already_exists"},
        )

    # 2. Hash password and create user
    user = User(
        email=payload.email,
        password_hash=get_password_hash(payload.password),
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)

    return {"id": str(user.id), "email": user.email}


class CurrentUserResponse(BaseModel):
    id: UUID
    email: str
    is_owner: bool
    is_demo: bool
    demo_expires_at: datetime | None
    can_invoke: bool


@router.get("/me", response_model=CurrentUserResponse)
async def get_me(
    current_user: UUID = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    user = await session.get(User, current_user)

    if user is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "invalid_token"},
            headers={"WWW-Authenticate": "Bearer"},
        )

    can_invoke = user.is_owner or (
        user.is_demo
        and user.demo_expires_at is not None
        and user.demo_expires_at > datetime.now(timezone.utc)
    )

    return CurrentUserResponse(
        id=user.id,
        email=user.email,
        is_owner=user.is_owner,
        is_demo=user.is_demo,
        demo_expires_at=user.demo_expires_at,
        can_invoke=can_invoke,
    )


@router.post("/logout", status_code=204)
async def logout(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    raw_token = request.cookies.get(REFRESH_COOKIE_NAME)

    if raw_token:
        await logout_session(
            session,
            raw_token=raw_token,
        )

    await session.commit()

    response = Response(status_code=204)

    response.delete_cookie(
        key=REFRESH_COOKIE_NAME,
        path="/auth",
        httponly=True,
        secure=True,
        samesite="lax",
    )

    for path in ("/", "/auth"):
        response.delete_cookie(
            key=CSRF_COOKIE_NAME,
            path=path,
            secure=True,
            samesite="lax",
        )

    return response
