#auth/sessions.py
import hashlib
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AuthSession

REFRESH_TOKEN_BYTES = 32          # 256 bits of entropy
REFRESH_TOKEN_EXPIRE_DAYS = 14    # Blueprint §4.4


def _hash_token(raw_token: str) -> str:
    """SHA-256 hex digest. Single source of truth for hashing algorithm."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


async def create_session(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    family_id: uuid.UUID | None = None,
    parent_id: uuid.UUID | None = None,
    user_agent: str | None = None,
    ip: str | None = None,
) -> tuple[str, AuthSession]:
    """
    Create a new refresh token session.
    Returns: (raw_token, AuthSession_row)
    - raw_token: returned once, never stored, goes into httpOnly cookie
    - AuthSession_row: persisted with only the SHA-256 hash
    """
    raw_token = secrets.token_urlsafe(REFRESH_TOKEN_BYTES)
    token_hash = _hash_token(raw_token)

    if family_id is None:
        family_id = uuid.uuid4()

    new_session = AuthSession(
        user_id=user_id,
        family_id=family_id,
        token_hash=token_hash,
        parent_id=parent_id,
        user_agent=user_agent,
        ip=ip,
        expires_at=datetime.now(timezone.utc) + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS),
    )

    session.add(new_session)
    await session.flush()

    return raw_token, new_session


async def _lock_token_family(
    session: AsyncSession,
    token_hash: str,
) -> None:
    family_id = await session.scalar(
        select(AuthSession.family_id).where(
            AuthSession.token_hash == token_hash
        )
    )

    if family_id is not None:
        lock_key = int.from_bytes(
            family_id.bytes[:8],
            byteorder="big",
            signed=True,
        )

        await session.execute(
            select(func.pg_advisory_xact_lock(lock_key))
        )

async def consume_session(
    session: AsyncSession,
    *,
    raw_token: str,
) -> AuthSession | None:
    """
    Validate a refresh token and detect reuse attacks.
    Returns: AuthSession row if valid, None if not found/revoked/expired.
    If a revoked token is presented, triggers family revocation (theft detection).
    """
    token_hash = _hash_token(raw_token)
    await _lock_token_family(session, token_hash)

    result = await session.execute(
        select(AuthSession)
        .where(AuthSession.token_hash == token_hash)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    row = result.scalar_one_or_none()

    if row is None:
        return None

    if row.revoked_at is not None:
        # Reuse of a rotated token → revoke entire family (theft detection)
        await revoke_family(session, family_id=row.family_id, reason="reuse")
        return None

    if row.expires_at < datetime.now(timezone.utc):
        return None  # Expired (normal logout, not an attack)

    # Update last_used_at
    row.last_used_at = datetime.now(timezone.utc)
    await session.flush()

    return row


async def revoke_session(
    session: AsyncSession,
    *,
    session_id: uuid.UUID,
    reason: str,
) -> None:
    """Revoke a specific session (logout, logout-all, etc.)."""
    await session.execute(
        update(AuthSession)
        .where(AuthSession.id == session_id)
        .values(
            revoked_at=datetime.now(timezone.utc),
            revoked_reason=reason,
        )
    )
    await session.flush()


async def revoke_family(
    session: AsyncSession,
    *,
    family_id: uuid.UUID,
    reason: str,
) -> None:
    """Revoke all sessions in a family (token theft detection)."""
    await session.execute(
        update(AuthSession)
        .where(AuthSession.family_id == family_id)
        .values(
            revoked_at=datetime.now(timezone.utc),
            revoked_reason=reason,
        )
    )
    await session.flush()

async def logout_session(
    session: AsyncSession,
    *,
    raw_token: str,
) -> None:
    await _lock_token_family(session, _hash_token(raw_token))

    result = await session.execute(
        select(AuthSession)
        .where(
            AuthSession.token_hash == _hash_token(raw_token)
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    row = result.scalar_one_or_none()

    if row is not None:
        await revoke_family(
            session,
            family_id=row.family_id,
            reason="logout",
        )
