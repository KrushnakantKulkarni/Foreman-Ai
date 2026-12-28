import asyncio
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import Request
from jose import jwt
from sqlalchemy import func, select, text, update

from app.api.routes import documents
from app.auth.tokens import ALGORITHM, create_access_token
from app.core.config import settings
from app.db.models import Document, DocumentUpload, User
from app.db.session import AsyncSessionLocal, engine
from app.documents import ingestion
from app.documents.ingestion import BoundedMultipartParser
from app.main import app
from tests.unit.test_document_ingestion import make_pdf


async def make_user(session, role="owner"):
    expires = None
    if role in {"active", "expired"}:
        expires = datetime.now(timezone.utc) + timedelta(hours=1 if role == "active" else -1)
    user = User(email=f"{uuid4()}@example.test", password_hash="test",
                is_owner=role == "owner", is_demo=expires is not None, demo_expires_at=expires)
    session.add(user)
    await session.commit()
    return user.id


def headers(user):
    return {"Authorization": f"Bearer {create_access_token(user)}"}


def post(client, user, name="same.txt", data=b"plain text"):
    return client.post("/documents", headers=headers(user), files={"file": (name, data, "image/png")})


def seed(session, user, count):
    session.add_all([
        DocumentUpload(user_id=user, filename="same.txt", content_type="text/plain", size_bytes=1)
        for _ in range(count)
    ])


@pytest.mark.parametrize("kind", ["missing", "malformed", "expired", "non_demo", "expired_demo"])
async def test_rejected_before_body(client, db_session, kind):
    request_headers = {}
    code = "invalid_token"
    if kind == "malformed":
        request_headers = {"Authorization": "Bearer invalid"}
    elif kind == "expired":
        token = jwt.encode({"sub": str(uuid4()), "exp": datetime.now(timezone.utc) - timedelta(hours=1)},
                           settings.SECRET_KEY, algorithm=ALGORITHM)
        request_headers = {"Authorization": f"Bearer {token}"}
    elif kind in {"non_demo", "expired_demo"}:
        request_headers = headers(await make_user(db_session, "expired" if kind == "expired_demo" else "regular"))
        code = "demo_expired" if kind == "expired_demo" else "demo_required"

    async def body():
        pytest.fail("Rejected request read the body")
        yield b""

    response = await client.post("/documents", headers={**request_headers, "Content-Type": "multipart/form-data; boundary=b"},
                                 content=body())
    assert response.status_code == (401 if code == "invalid_token" else 403)
    assert response.json()["code"] == code
    if response.status_code == 403:
        for path in ("/documents", f"/documents/{uuid4()}"):
            assert (await client.get(path, headers=request_headers)).status_code in (200, 404)
        rejected = await client.delete(f"/documents/{uuid4()}", headers=request_headers)
        assert (rejected.status_code, rejected.json()["code"]) == (403, code)


async def test_formats_metadata_isolation_and_cascade(client, db_session):
    owner = await make_user(db_session)
    demo = await make_user(db_session, "active")
    uploads = []
    for user, name, data, mime, pages in (
        (owner, "same.txt", b"x" * 1200, "text/plain", [None, None]),
        (owner, "same.txt", b"duplicate", "text/plain", [None]),
        (demo, "notes.MARKDOWN", b"# header", "text/markdown", [None]),
        (owner, "pages.pdf", make_pdf("first", "", "third"), "application/pdf", [1, 3]),
    ):
        response = await post(client, user, name, data)
        assert response.status_code == 201, response.text
        metadata = response.json()
        assert set(metadata) == {"id", "filename", "content_type", "size_bytes", "chunk_count",
                                 "status", "created_at", "updated_at"}
        assert (metadata["filename"], metadata["content_type"], metadata["size_bytes"],
                metadata["chunk_count"], metadata["status"]) == (name, mime, len(data), len(pages), "parsed")
        chunks = (await db_session.scalars(select(Document).where(
            Document.user_id == user, Document.upload_id == UUID(metadata["id"]),
        ).order_by(Document.chunk_index))).all()
        assert [(c.chunk_index, c.page_number, c.embedding) for c in chunks] == [
            (i, page, None) for i, page in enumerate(pages)
        ]
        assert (await client.get(f'/documents/{metadata["id"]}', headers=headers(user))).json() == metadata
        uploads.append(metadata)

    first, duplicate, markdown, pdf = [upload["id"] for upload in uploads]
    assert first != duplicate
    assert {doc["id"] for doc in (await client.get("/documents", headers=headers(owner))).json()} == {first, duplicate, pdf}
    assert (await client.get("/documents", headers=headers(demo))).json() == [uploads[2]]
    for method in (client.get, client.delete):
        problems = []
        for id in (first, uuid4()):
            response = await method(f"/documents/{id}", headers=headers(demo))
            assert response.status_code == 404
            problems.append({k: v for k, v in response.json().items() if k not in {"request_id", "instance"}})
        assert problems[0] == problems[1]
        assert problems[0]["code"] == "document_not_found"

    db_session.add(Document(user_id=owner, filename="same.txt", content="legacy"))
    await db_session.commit()
    deleted = await client.delete(f"/documents/{first}", headers=headers(owner))
    assert deleted.status_code == 204 and deleted.content == b""
    remaining = (await db_session.scalars(select(Document.upload_id).where(Document.user_id == owner))).all()
    assert sorted(str(id) for id in remaining) == sorted(["None", duplicate, pdf, pdf])
    assert (await client.get(f"/documents/{markdown}", headers=headers(demo))).status_code == 200
    assert (await client.delete(f"/documents/{markdown}", headers=headers(demo))).status_code == 204


async def test_pagination_and_expired_demo_reads(client, db_session):
    user = await make_user(db_session, "expired")
    seed(db_session, user, 52)
    await db_session.commit()
    auth = headers(user)
    all_ids = (await db_session.scalars(select(DocumentUpload.id).where(
        DocumentUpload.user_id == user,
    ).order_by(DocumentUpload.created_at, DocumentUpload.id))).all()
    for suffix, expected in (("", all_ids[:20]), ("?limit=50&offset=1", all_ids[1:51])):
        response = await client.get("/documents" + suffix, headers=auth)
        assert response.status_code == 200
        assert [doc["id"] for doc in response.json()] == list(map(str, expected))
    assert (await client.get(f"/documents/{all_ids[0]}", headers=auth)).status_code == 200
    for path in ("/documents?limit=51", "/documents?limit=0", "/documents?offset=-1", "/documents/not-a-uuid"):
        assert (await client.get(path, headers=auth)).status_code == 422


async def test_demo_rechecked_after_preparation(client, db_session, monkeypatch):
    user = await make_user(db_session, "active")
    entered, resume = threading.Event(), threading.Event()
    prepare = ingestion._prepare

    def pause_parsing(*args):
        assert engine.pool.checkedout() == 0
        entered.set()
        assert resume.wait(10)
        assert engine.pool.checkedout() == 0
        return prepare(*args)

    monkeypatch.setattr(ingestion, "_prepare", pause_parsing)
    task = asyncio.create_task(post(client, user))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        async with AsyncSessionLocal.begin() as session:
            await session.execute(update(User).where(User.id == user).values(
                demo_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)
            ))
    finally:
        resume.set()
        response = await asyncio.wait_for(task, 10)
    assert (response.status_code, response.json()["code"]) == (403, "demo_expired")
    assert (await client.get("/documents", headers=headers(user))).json() == []


async def test_persistence_failure_rolls_back_and_releases_admission(db_session, monkeypatch):
    user = await make_user(db_session)
    create = documents.repository.create_upload_with_chunks

    async def fail_after_flush(*args, **kwargs):
        await create(*args, **kwargs)
        raise RuntimeError("synthetic persistence failure")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                 base_url="http://test") as client:
        with monkeypatch.context() as patch:
            patch.setattr(documents.repository, "create_upload_with_chunks", fail_after_flush)
            failed = await post(client, user, data=b"x" * 1200)
        assert (failed.status_code, failed.json()["code"]) == (500, "internal_server_error")
        assert await documents.repository.count_uploads(db_session, user_id=user) == 0
        assert await db_session.scalar(select(func.count(Document.id)).where(Document.user_id == user)) == 0
        assert (await post(client, user)).status_code == 201


async def test_concurrent_quota_waits_for_postgresql_row_lock(client, db_session, monkeypatch):
    user = await make_user(db_session)
    seed(db_session, user, 19)
    await db_session.commit()
    lock_user = documents.repository.lock_user
    pids = []

    async def observe_lock(session, *, user_id):
        assert await session.scalar(text("SHOW transaction_isolation")) == "read committed"
        pids.append(await session.scalar(text("SELECT pg_backend_pid()")))
        await lock_user(session, user_id=user_id)

    monkeypatch.setattr(documents.repository, "lock_user", observe_lock)
    tasks = []
    try:
        async with asyncio.timeout(15):
            async with AsyncSessionLocal.begin() as blocker:
                blocker_pid = await blocker.scalar(text("SELECT pg_backend_pid()"))
                await lock_user(blocker, user_id=user)
                tasks = [asyncio.create_task(post(client, user)) for _ in range(2)]
                while len(pids) != 2:
                    await asyncio.sleep(0.02)
                assert len(set(pids + [blocker_pid])) == 3
                for pid in pids:
                    while blocker_pid not in await blocker.scalar(
                        text("SELECT pg_blocking_pids(:pid)"), {"pid": pid}
                    ):
                        # A second waiter can queue directly behind the first.
                        blockers = await blocker.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": pid})
                        if set(blockers) & set(pids):
                            break
                        await asyncio.sleep(0.02)
                assert not any(task.done() for task in tasks)
            results = await asyncio.gather(*tasks)
    finally:
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
    assert sorted(response.status_code for response in results) == [201, 409]
    assert next(r for r in results if r.status_code == 409).json()["code"] == "document_quota_exceeded"
    assert await documents.repository.count_uploads(db_session, user_id=user) == 20


async def test_admission_stays_occupied_during_repeated_cancel_cleanup(client, db_session, monkeypatch):
    user = await make_user(db_session)
    receiving = [asyncio.Event(), asyncio.Event()]
    waiting_for_tail = [asyncio.Event(), asyncio.Event()]
    release_body = asyncio.Event()
    closing, release_close = threading.Event(), threading.Event()
    original_close = BoundedMultipartParser.close_files
    body = (b'--b\r\nContent-Disposition: form-data; name="file"; filename="held.txt"\r\n\r\n'
            + b'x' * (2 * 1024 * 1024))

    def slow_close(parser):
        if not parser.complete:
            assert any(file._rolled for file in parser._files_to_close_on_error)
            closing.set()
            assert release_close.wait(10)
        original_close(parser)

    monkeypatch.setattr(BoundedMultipartParser, "close_files", slow_close)

    def request(index):
        async def receive():
            if not receiving[index].is_set():
                receiving[index].set()
                return {"type": "http.request", "body": body, "more_body": True}
            assert engine.pool.checkedout() == 0
            waiting_for_tail[index].set()
            await release_body.wait()
            return {"type": "http.request", "body": b"\r\n--b--\r\n", "more_body": False}

        return Request({"type": "http", "method": "POST", "path": "/documents",
                        "headers": [(b"content-type", b"multipart/form-data; boundary=b")]}, receive)

    tasks = [asyncio.create_task(documents.upload_document(request(i), user)) for i in range(2)]
    try:
        async with asyncio.timeout(10):
            await asyncio.gather(*(event.wait() for event in receiving))
            # Reach the second body read before cancelling, so the spool has rolled.
            while not all(event.is_set() for event in waiting_for_tail):
                await asyncio.sleep(0.01)
            rejected = await post(client, user)
            assert (rejected.status_code, rejected.json()["code"]) == (429, "upload_capacity_exceeded")
            tasks[0].cancel()
            assert await asyncio.to_thread(closing.wait, 5)
            tasks[0].cancel()
            assert (await post(client, user)).status_code == 429
            assert not tasks[0].done()
    finally:
        release_close.set()
        release_body.set()
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    assert isinstance(outcomes[0], asyncio.CancelledError)
    assert outcomes[1].status_code == 422
    assert (await post(client, user)).status_code == 201


@pytest.mark.parametrize("confirmed", [True, False])
@pytest.mark.parametrize("cancel", [True, False])
async def test_exceptional_spool_cleanup_controls_admission(client, db_session, monkeypatch, caplog, confirmed, cancel):
    from starlette import formparsers

    user = await make_user(db_session)
    slots = threading.BoundedSemaphore(2)
    monkeypatch.setattr(documents, "upload_slots", slots)
    create = AsyncMock(wraps=documents.repository.create_upload_with_chunks)
    monkeypatch.setattr(documents.repository, "create_upload_with_chunks", create)
    closing, resume = threading.Event(), threading.Event()
    files = []
    original = formparsers.SpooledTemporaryFile

    def tracked(*args, **kwargs):
        file = original(*args, **kwargs)
        real_close = file.close
        files.append((file, real_close))

        def broken_close():
            assert file._rolled
            closing.set()
            if cancel:
                assert resume.wait(10)
            if confirmed:
                real_close()
            raise OSError("private path")

        file.close = broken_close
        return file

    body = (b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.txt"\r\n\r\n'
            + b"x" * (2 * 1024 * 1024))
    content_type = "multipart/form-data; boundary=b"
    try:
        with monkeypatch.context() as patch:
            patch.setattr(formparsers, "SpooledTemporaryFile", tracked)
            if cancel:
                async def receive():
                    return {"type": "http.request", "body": body + b"\r\n--b--\r\n", "more_body": False}

                request = Request({"type": "http", "method": "POST", "path": "/documents",
                                   "headers": [(b"content-type", content_type.encode())]}, receive)
                task = asyncio.create_task(documents.upload_document(request, user))
                try:
                    assert await asyncio.to_thread(closing.wait, 5)
                    for _ in range(2):
                        task.cancel()
                        await asyncio.sleep(0)
                        assert not task.done()
                finally:
                    resume.set()
                    outcome, = await asyncio.gather(task, return_exceptions=True)
                if confirmed:
                    assert isinstance(outcome, asyncio.CancelledError)
                else:
                    assert isinstance(outcome, ingestion.SpoolCleanupUnconfirmed)
            else:
                response = await client.post("/documents", content=body, headers={
                    **headers(user), "Content-Type": content_type,
                })
                expected = (422, "invalid_multipart")
                assert (response.status_code, response.json()["code"]) == expected

        create.assert_not_awaited()
        assert ingestion.resource_admission_blocked.is_set() == (not confirmed)
        if not confirmed:
            assert "Multipart spool closure unconfirmed" in caplog.text
            assert "Resource cleanup unconfirmed for multipart spool" in caplog.text
        assert "private path" not in caplog.text
        assert await db_session.scalar(select(func.count()).select_from(DocumentUpload)) == 0
        assert len(files) == 1 and files[0][0].closed == confirmed
        assert slots.acquire(blocking=False)
        second = slots.acquire(blocking=False)
        assert second == confirmed
        if second:
            slots.release()
        assert (await post(client, user)).status_code == (201 if confirmed else 429)
        assert create.await_count == int(confirmed)
        slots.release()
    finally:
        for file, real_close in files:
            file.close = real_close
            real_close()


async def test_cleanup_only_failure_preserves_cleanup_error_and_admission(client, db_session, monkeypatch, caplog):
    user = await make_user(db_session)
    slots = threading.BoundedSemaphore(2)
    monkeypatch.setattr(documents, "upload_slots", slots)
    create = AsyncMock(wraps=documents.repository.create_upload_with_chunks)
    monkeypatch.setattr(documents.repository, "create_upload_with_chunks", create)
    original_close = BoundedMultipartParser.close_files

    def unconfirmed_close(parser):
        original_close(parser)
        raise ingestion.SpoolCleanupUnconfirmed()

    with monkeypatch.context() as patch:
        patch.setattr(BoundedMultipartParser, "close_files", unconfirmed_close)
        response = await post(client, user)
    assert (response.status_code, response.json()["code"]) == (503, "upload_cleanup_failed")
    assert ingestion.resource_admission_blocked.is_set()
    assert "Resource cleanup unconfirmed for multipart spool" in caplog.text
    create.assert_not_awaited()
    assert await db_session.scalar(select(func.count()).select_from(DocumentUpload)) == 0
    assert slots.acquire(blocking=False)
    assert not slots.acquire(blocking=False)
    slots.release()
    blocked = await post(client, user)
    assert (blocked.status_code, blocked.json()["code"]) == (503, "resource_cleanup_unconfirmed")
    create.assert_not_awaited()
