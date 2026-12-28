import asyncio
import logging
import sys
from contextlib import asynccontextmanager
from dataclasses import asdict
from threading import BoundedSemaphore
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.exc import SQLAlchemyError

from app.api.deps import get_current_user
from app.core.budget import BudgetCleanupUnconfirmed, BudgetError, paid_stage
from app.core.config import settings
from app.core.demo_access import require_demo_access
from app.core.rate_limiter import enforce_rate_limit
from app.db.models import DocumentUpload
from app.db.repository import DocumentRepository
from app.db.session import AsyncSessionLocal, managed_session
from app.documents.ingestion import (
    PreparedUpload, ResourceCleanupUnconfirmed, SpoolCleanupUnconfirmed, cleanup_resource, prepare_upload,
    require_resource_capacity, resource_admission_blocked, wait_for_cleanup,
)
from app.llm.embeddings import (
    MODEL, OPERATION_TIMEOUT, EmbeddingCleanupUnconfirmed, EmbeddingError, EmbeddingTimeout, embed_texts,
)
from app.models.document import DocumentMetadata
from app.llm.metering import record_embedding_usage

router = APIRouter(prefix="/documents", tags=["Documents"])
repository = DocumentRepository()
upload_slots = BoundedSemaphore(2)
embedding_slots = BoundedSemaphore(2)
EMBEDDING_FAILURE_TIMEOUT = 10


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


def _embedding_conflict() -> HTTPException:
    return HTTPException(409, detail={"code": "embedding_conflict"})


async def _lock_upload(session, user_id: UUID, id: UUID) -> DocumentUpload | None:
    await session.connection(execution_options={"isolation_level": "READ COMMITTED"})
    await repository.lock_user(session, user_id=user_id)
    return await repository.get_upload_by_id(session, id=id, user_id=user_id, lock=True)


class _EmbeddingCommitUnconfirmed(Exception):
    pass


@asynccontextmanager
async def _embedding_transaction(deadline: float):
    session = AsyncSessionLocal()
    try:
        async with asyncio.timeout_at(deadline):
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError
            yield session
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError
            try:
                await session.commit()
            except (Exception, asyncio.CancelledError):
                raise _EmbeddingCommitUnconfirmed from None
    finally:
        # The operation timer must not interrupt rollback or connection return.
        await cleanup_resource(session.close, "embedding transaction", error=EmbeddingCleanupUnconfirmed())


async def _fail_embedding(user_id: UUID, id: UUID, run_id: UUID) -> None:
    deadline = asyncio.get_running_loop().time() + EMBEDDING_FAILURE_TIMEOUT
    async with _embedding_transaction(deadline) as session:
        upload = await _lock_upload(session, user_id, id)
        if upload is not None and upload.status == "processing" and upload.embedding_run_id == run_id:
            upload.status = "failed"


async def _finish_embedding(user_id, id, run_id, chunks, vectors, cancelled, deadline):
    async with _embedding_transaction(deadline) as session:
        upload = await _lock_upload(session, user_id, id)
        await require_demo_access(session, user_id)
        if upload is None or upload.status != "processing" or upload.embedding_run_id != run_id:
            raise _embedding_conflict()
        if await repository.embedding_chunks(session, upload, lock=True) != chunks:
            raise _embedding_conflict()
        await repository.store_embeddings(session, upload, chunks, vectors)
        upload.embedding_model = MODEL
        upload.status = "ready"
        await session.flush()
        metadata = _metadata(upload, len(chunks))
        if cancelled.is_set():
            raise asyncio.CancelledError
        return metadata


@router.post("/{id}/embed")
async def embed_document(id: UUID, user_id: UUID = Depends(get_current_user)) -> DocumentMetadata:
    cancelled = asyncio.Event()
    deadline = asyncio.get_running_loop().time() + OPERATION_TIMEOUT

    async def run():
        release_slot = False
        usage = []
        run_id = uuid4()
        try:
            async with _embedding_transaction(deadline) as session:
                upload = await _lock_upload(session, user_id, id)
                await require_demo_access(session, user_id)
                if upload is None:
                    raise _not_found()
                if upload.status == "ready":
                    row = await repository.get_upload_with_chunk_count(session, id=id, user_id=user_id)
                    return _metadata(*row)
                if upload.status not in {"parsed", "failed"} or await repository.has_processing_upload(session, user_id):
                    raise _embedding_conflict()
                api_key = settings.openai_api_key
                if not api_key or not api_key.strip():
                    raise HTTPException(503, detail={"code": "embedding_provider_unavailable"})
                require_resource_capacity()
                if not embedding_slots.acquire(blocking=False):
                    raise HTTPException(429, detail={"code": "embedding_capacity_exceeded"})
                release_slot = True
                chunks = await repository.embedding_chunks(session, upload)
                if not 0 < len(chunks) <= 1000:
                    raise _embedding_conflict()
                if cancelled.is_set():
                    raise asyncio.CancelledError
                await enforce_rate_limit("document-embed", str(user_id), limit=2)
                if cancelled.is_set():
                    raise asyncio.CancelledError
                upload.status = "processing"
                upload.embedding_run_id = run_id
                await session.flush()
                if cancelled.is_set():
                    raise asyncio.CancelledError

            try:
                with paid_stage(user_id, run_id, "document"):
                    vectors = await embed_texts(
                        [chunk.content for chunk in chunks], api_key=api_key, usage=usage, cancelled=cancelled,
                        deadline=deadline,
                    )
                if cancelled.is_set():
                    raise asyncio.CancelledError
                return await _finish_embedding(user_id, id, run_id, chunks, vectors, cancelled, deadline)
            except (EmbeddingCleanupUnconfirmed, _EmbeddingCommitUnconfirmed):
                raise
            except (Exception, asyncio.CancelledError) as exc:
                if isinstance(exc, BudgetError) and exc.detail["code"] == "budget_reservation_uncertain":
                    if isinstance(exc, BudgetCleanupUnconfirmed):
                        release_slot = False
                    raise
                if not resource_admission_blocked.is_set():
                    try:
                        await _fail_embedding(user_id, id, run_id)
                    except Exception as cleanup_error:
                        logging.getLogger(__name__).error(
                            "Embedding failure state unconfirmed (%s)", type(cleanup_error).__name__,
                        )
                if isinstance(exc, (HTTPException, asyncio.CancelledError)):
                    raise
                if isinstance(exc, (EmbeddingTimeout, TimeoutError)):
                    raise
                if isinstance(exc, EmbeddingError):
                    raise HTTPException(503, detail={"code": "embedding_provider_unavailable"}) from None
                raise HTTPException(503, detail={"code": "embedding_state_unavailable"}) from None
        except (EmbeddingTimeout, TimeoutError):
            raise HTTPException(504, detail={"code": "embedding_timeout"}) from None
        except EmbeddingCleanupUnconfirmed:
            release_slot = False
            logging.getLogger(__name__).error("Embedding cleanup unconfirmed")
            raise HTTPException(503, detail={"code": "embedding_cleanup_unconfirmed"}) from None
        except _EmbeddingCommitUnconfirmed:
            logging.getLogger(__name__).error("Embedding commit outcome unconfirmed")
            raise HTTPException(503, detail={"code": "embedding_state_unavailable"}) from None
        except SQLAlchemyError:
            raise HTTPException(503, detail={"code": "embedding_state_unavailable"}) from None
        finally:
            accounting_closed = await record_embedding_usage(usage, user_id=user_id)
            if release_slot and accounting_closed and not resource_admission_blocked.is_set():
                embedding_slots.release()
            if not accounting_closed and sys.exception() is None:
                raise ResourceCleanupUnconfirmed()

    return await wait_for_cleanup(asyncio.create_task(run()), cancelled.set)


async def _persist(user_id: UUID, prepared: PreparedUpload, cancelled: asyncio.Event) -> DocumentMetadata:
    async with managed_session(AsyncSessionLocal(), commit=True) as session:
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
    async with managed_session(AsyncSessionLocal()) as session:
        await require_demo_access(session, user_id)
    if not upload_slots.acquire(blocking=False):
        raise HTTPException(429, detail={"code": "upload_capacity_exceeded"})
    if resource_admission_blocked.is_set():
        upload_slots.release()
        require_resource_capacity()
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
        if release_slot and not resource_admission_blocked.is_set():
            upload_slots.release()


@router.get("")
async def list_documents(
    user_id: UUID = Depends(get_current_user),
    limit: int = Query(20, ge=1, le=50),
    offset: int = Query(0, ge=0),
) -> list[DocumentMetadata]:
    async with managed_session(AsyncSessionLocal()) as session:
        rows = await repository.list_uploads(session, user_id=user_id, limit=limit, offset=offset)
        return [_metadata(upload, count) for upload, count in rows]


@router.get("/{id}")
async def get_document(id: UUID, user_id: UUID = Depends(get_current_user)) -> DocumentMetadata:
    async with managed_session(AsyncSessionLocal()) as session:
        row = await repository.get_upload_with_chunk_count(session, id=id, user_id=user_id)
        if row is None:
            raise _not_found()
        return _metadata(*row)


@router.delete("/{id}", status_code=204)
async def delete_document(id: UUID, user_id: UUID = Depends(get_current_user)) -> Response:
    async with managed_session(AsyncSessionLocal(), commit=True) as session:
        upload = await _lock_upload(session, user_id, id)
        await require_demo_access(session, user_id)
        if upload is None:
            raise _not_found()
        if upload.status == "processing":
            raise _embedding_conflict()
        if not await repository.delete_upload(session, id=id, user_id=user_id):
            raise _not_found()
    return Response(status_code=204)
