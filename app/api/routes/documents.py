import asyncio
from dataclasses import asdict
from threading import BoundedSemaphore
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from app.api.deps import get_current_user
from app.core.demo_access import require_demo_access
from app.db.models import DocumentUpload
from app.db.repository import DocumentRepository
from app.db.session import AsyncSessionLocal
from app.documents.ingestion import PreparedUpload, SpoolCleanupUnconfirmed, prepare_upload, wait_for_cleanup
from app.models.document import DocumentMetadata

router = APIRouter(prefix="/documents", tags=["Documents"])
repository = DocumentRepository()
upload_slots = BoundedSemaphore(2)


def _metadata(upload: DocumentUpload, chunk_count: int) -> DocumentMetadata:
    return DocumentMetadata(
        id=upload.id,
        filename=upload.filename,
        content_type=upload.content_type,
        size_bytes=upload.size_bytes,
        chunk_count=chunk_count,
        status=upload.status,
        created_at=upload.created_at,
        updated_at=upload.updated_at,
    )


def _not_found() -> HTTPException:
    return HTTPException(404, detail={"code": "document_not_found"})


async def _persist(user_id: UUID, prepared: PreparedUpload, cancelled: asyncio.Event) -> DocumentMetadata:
    async with AsyncSessionLocal.begin() as session:
        # The count needs a fresh snapshot after any wait for the user's lock.
        await session.connection(execution_options={"isolation_level": "READ COMMITTED"})
        await repository.lock_user(session, user_id=user_id)
        await require_demo_access(session, user_id)
        if cancelled.is_set():
            raise asyncio.CancelledError
        if await repository.count_uploads(session, user_id=user_id) >= 20:
            raise HTTPException(409, detail={"code": "document_quota_exceeded"})
        upload = await repository.create_upload_with_chunks(
            session,
            user_id=user_id,
            filename=prepared.filename,
            content_type=prepared.content_type,
            size_bytes=prepared.size_bytes,
            chunks=[asdict(chunk) for chunk in prepared.chunks],
        )
        metadata = _metadata(upload, len(prepared.chunks))
        if cancelled.is_set():
            raise asyncio.CancelledError
        return metadata


@router.post("", status_code=201)
async def upload_document(
    request: Request, user_id: UUID = Depends(get_current_user),
) -> DocumentMetadata:
    async with AsyncSessionLocal() as session:
        await require_demo_access(session, user_id)
    if not upload_slots.acquire(blocking=False):
        raise HTTPException(429, detail={"code": "upload_capacity_exceeded"})
    release_slot = True
    try:
        prepared = await prepare_upload(request)
        cancelled = asyncio.Event()
        task = asyncio.create_task(_persist(user_id, prepared, cancelled))
        return await wait_for_cleanup(task, cancelled.set)
    except SpoolCleanupUnconfirmed:
        # Unconfirmed spools can reduce capacity until a controlled restart.
        release_slot = False
        raise
    finally:
        if release_slot:
            upload_slots.release()


@router.get("")
async def list_documents(
    user_id: UUID = Depends(get_current_user),
    limit: int = Query(20, ge=1, le=50),
    offset: int = Query(0, ge=0),
) -> list[DocumentMetadata]:
    async with AsyncSessionLocal() as session:
        rows = await repository.list_uploads(session, user_id=user_id, limit=limit, offset=offset)
        return [_metadata(upload, count) for upload, count in rows]


@router.get("/{id}")
async def get_document(id: UUID, user_id: UUID = Depends(get_current_user)) -> DocumentMetadata:
    async with AsyncSessionLocal() as session:
        row = await repository.get_upload_with_chunk_count(session, id=id, user_id=user_id)
        if row is None:
            raise _not_found()
        return _metadata(*row)


@router.delete("/{id}", status_code=204)
async def delete_document(id: UUID, user_id: UUID = Depends(get_current_user)) -> Response:
    async with AsyncSessionLocal.begin() as session:
        await repository.lock_user(session, user_id=user_id)
        await require_demo_access(session, user_id)
        if not await repository.delete_upload(session, id=id, user_id=user_id):
            raise _not_found()
    return Response(status_code=204)
