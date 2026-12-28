import hashlib
import hmac
import json
from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import IdempotencyKey


def validate_key(key: str) -> None:
    if (
        not 1 <= len(key) <= 128
        or not key.isascii()
        or any(not 33 <= ord(char) <= 126 for char in key)
    ):
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_idempotency_key"},
        )


def hash_key(key: str) -> str:
    validate_key(key)
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def fingerprint(payload: dict) -> str:
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )

    return hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def scope_conditions(
    user_id: UUID,
    thread_id: UUID,
    operation: str,
    key_hash: str,
):
    return (
        IdempotencyKey.user_id == user_id,
        IdempotencyKey.thread_id == thread_id,
        IdempotencyKey.operation == operation,
        IdempotencyKey.key_hash == key_hash,
    )


async def find_replay(
    session: AsyncSession,
    *,
    user_id: UUID,
    thread_id: UUID,
    operation: str,
    key: str,
    payload: dict,
) -> dict | None:
    record = await session.scalar(
        select(IdempotencyKey).where(
            *scope_conditions(
                user_id,
                thread_id,
                operation,
                hash_key(key),
            )
        )
    )

    if record is None:
        return None

    if not hmac.compare_digest(
        record.request_hash,
        fingerprint(payload),
    ):
        raise HTTPException(
            status_code=409,
            detail={"code": "idempotency_conflict"},
        )

    if (
        record.status == "completed"
        and isinstance(record.response_body, dict)
    ):
        return record.response_body

    if record.status in {"failed", "outcome_unknown"}:
        raise HTTPException(
            status_code=409,
            detail={"code": f"idempotency_{record.status}"},
        )

    raise HTTPException(
        status_code=409,
        detail={"code": "idempotency_in_progress"},
    )


async def reserve_request(
    session: AsyncSession,
    *,
    user_id: UUID,
    thread_id: UUID,
    operation: str,
    key: str,
    payload: dict,
    run_id: UUID | None = None,
    commit: bool = True,
) -> dict | None:
    statement = (
        insert(IdempotencyKey)
        .values(
            user_id=user_id,
            thread_id=thread_id,
            operation=operation,
            key_hash=hash_key(key),
            request_hash=fingerprint(payload),
            status="pending",
            run_id=run_id,
        )
        .on_conflict_do_nothing(
            index_elements=[
                "user_id",
                "thread_id",
                "operation",
                "key_hash",
            ]
        )
        .returning(IdempotencyKey.key_hash)
    )

    reserved = await session.scalar(statement)

    if reserved is not None:
        if commit:
            await session.commit()
        return None

    replay = await find_replay(
        session,
        user_id=user_id,
        thread_id=thread_id,
        operation=operation,
        key=key,
        payload=payload,
    )

    if replay is None:
        raise HTTPException(
            status_code=409,
            detail={"code": "idempotency_in_progress"},
        )

    return replay


async def complete_request(
    session: AsyncSession,
    *,
    user_id: UUID,
    thread_id: UUID,
    operation: str,
    key: str,
    payload: dict,
    response: dict,
    run_id: UUID | None = None,
    commit: bool = True,
) -> None:
    result = await session.execute(
        update(IdempotencyKey)
        .where(
            *scope_conditions(
                user_id,
                thread_id,
                operation,
                hash_key(key),
            ),
            IdempotencyKey.status == "pending",
            IdempotencyKey.request_hash == fingerprint(payload),
            *([IdempotencyKey.run_id == run_id] if run_id is not None else []),
        )
        .values(
            status="completed",
            response_body=response,
            completed_at=datetime.now(timezone.utc),
        )
    )

    if result.rowcount != 1:
        if commit:
            await session.rollback()
        raise RuntimeError("Idempotency completion failed")

    if commit:
        await session.commit()


async def fail_request(
    session: AsyncSession,
    *,
    user_id: UUID,
    thread_id: UUID,
    operation: str,
    key: str,
    payload: dict,
    status: str,
    run_id: UUID | None = None,
    commit: bool = True,
) -> None:
    if status not in {"failed", "outcome_unknown"}:
        raise ValueError("Invalid terminal failure status")

    result = await session.execute(
        update(IdempotencyKey)
        .where(
            *scope_conditions(
                user_id,
                thread_id,
                operation,
                hash_key(key),
            ),
            IdempotencyKey.status == "pending",
            IdempotencyKey.request_hash == fingerprint(payload),
            *([IdempotencyKey.run_id == run_id] if run_id is not None else []),
        )
        .values(status=status)
    )

    if result.rowcount != 1:
        if commit:
            await session.rollback()
        raise RuntimeError("Idempotency failure update failed")

    if commit:
        await session.commit()


async def reconcile_interrupted_run(
    session: AsyncSession, *, user_id: UUID, thread_id: UUID, run_id: UUID,
) -> None:
    await session.execute(
        update(IdempotencyKey)
        .where(
            IdempotencyKey.user_id == user_id,
            IdempotencyKey.thread_id == thread_id,
            IdempotencyKey.run_id == run_id,
            IdempotencyKey.operation.in_(("invoke", "resume", "expire")),
            IdempotencyKey.status == "pending",
        )
        .values(status="outcome_unknown")
    )


async def purge_completed_requests(
    session: AsyncSession,
) -> int:
    from datetime import timedelta
    from sqlalchemy import delete

    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)

    result = await session.execute(
        delete(IdempotencyKey).where(
            IdempotencyKey.status == "completed",
            IdempotencyKey.completed_at < cutoff,
        )
    )

    await session.commit()

    return result.rowcount
