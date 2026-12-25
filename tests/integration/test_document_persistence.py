import runpy
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.db.models import Document, DocumentUpload, User
from app.db.repository import DocumentRepository

pytestmark = pytest.mark.asyncio

repo = DocumentRepository()


async def _make_user(session):
    user = User(email=f"{uuid4()}@example.test", password_hash="test-only")
    session.add(user)
    await session.flush()
    return user.id


async def test_additive_migration_upgrade_downgrade_preserves_legacy_rows(db_session):
    user_id = await _make_user(db_session)
    await db_session.commit()

    migration = runpy.run_path("alembic/versions/b005a_document_uploads.py")
    conn = await db_session.connection()

    def run_op(fn):
        def inner(sync_conn):
            with Operations.context(MigrationContext.configure(sync_conn)):
                fn()
        return inner

    # Start from pre-B005-A schema on isolated disposable data.
    await conn.run_sync(run_op(migration["downgrade"]))

    vec = [(i - 768) / 997 for i in range(1536)]
    legacy_1_id = uuid4()
    legacy_2_id = uuid4()
    for doc_id, content, index, emb in (
        (legacy_1_id, "legacy embedded content", 3, str(vec)),
        (legacy_2_id, "legacy unembedded content", 7, None),
    ):
        await db_session.execute(
            text(
                "INSERT INTO documents (id, user_id, filename, content, chunk_index, embedding) "
                "VALUES (:id, :uid, 'legacy.txt', :content, :idx, CAST(:emb AS vector))"
            ),
            {"id": doc_id, "uid": user_id, "content": content, "idx": index, "emb": emb},
        )
    await db_session.commit()

    async def snapshot(upgraded=False):
        columns = "id, user_id, filename, content, chunk_index, created_at, vector_send(embedding)"
        if upgraded:
            columns += ", upload_id, page_number"
        return (await db_session.execute(text(f"SELECT {columns} FROM documents ORDER BY content"))).all()

    before = await snapshot()
    assert len(before) == 2
    assert len(before[0][6]) == 4 + 1536 * 4
    assert before[1][6] is None
    expected_upgraded = [tuple(row) + (None, None) for row in before]

    conn = await db_session.connection()
    for operation in ("upgrade", "downgrade", "upgrade"):
        await conn.run_sync(run_op(migration[operation]))
        if operation == "upgrade":
            assert await snapshot(upgraded=True) == expected_upgraded
            assert await db_session.scalar(text("SELECT count(*) FROM document_uploads")) == 0
        else:
            assert await snapshot() == before
    await db_session.commit()


async def test_b006a_upgrade_preserves_b005_uploads_and_vectors(db_session):
    migration = runpy.run_path("alembic/versions/b006a_embedding_lifecycle.py")
    assert migration["down_revision"] == "b005a_document_uploads"
    user = await _make_user(db_session)
    upload = await repo.create_upload_with_chunks(
        db_session, user_id=user, filename="existing.txt", content_type="text/plain", size_bytes=8,
        chunks=[{"chunk_index": 0, "content": "existing"}],
    )
    db_session.add_all([
        Document(user_id=user, filename="legacy.txt", content="embedded", chunk_index=0,
                 embedding=[(i - 768) / 997 for i in range(1536)]),
        Document(user_id=user, filename="legacy.txt", content="unembedded", chunk_index=1),
    ])
    await db_session.flush()
    connection = await db_session.connection()

    def apply(sync_conn, operation):
        with Operations.context(MigrationContext.configure(sync_conn)):
            migration[operation]()

    async def snapshot():
        documents = (await connection.execute(text(
            "SELECT id, user_id, filename, content, chunk_index, created_at, upload_id, page_number, "
            "vector_send(embedding) FROM documents ORDER BY id"
        ))).all()
        uploads = (await connection.execute(text(
            "SELECT id, user_id, filename, content_type, size_bytes, status, created_at, updated_at "
            "FROM document_uploads ORDER BY id"
        ))).all()
        return documents, uploads

    await connection.run_sync(apply, "downgrade")
    before = await snapshot()
    assert sorted(len(row[-1]) if row[-1] is not None else 0 for row in before[0]) == [0, 0, 6148]
    await connection.run_sync(apply, "upgrade")
    assert await snapshot() == before
    assert (await connection.execute(text(
        "SELECT status, embedding_run_id, embedding_model FROM document_uploads WHERE id = :id"
    ), {"id": upload.id})).one() == ("parsed", None, None)
    await db_session.commit()


async def test_cross_tenant_parent_rejected_duplicate_filenames_and_cascade(setup_and_teardown_db):
    async with setup_and_teardown_db() as s:
        user_a = await _make_user(s)
        user_b = await _make_user(s)

        # Duplicate filenames allowed both within a tenant and across tenants (BAC-030.4).
        up_a1 = await repo.create_upload_with_chunks(
            s, user_id=user_a, filename="report.pdf", content_type="application/pdf", size_bytes=120,
            chunks=[
                {"content": "a1 p1", "chunk_index": 0, "page_number": 1},
                {"content": "a1 p2", "chunk_index": 1, "page_number": 2},
            ],
        )
        up_a2 = await repo.create_upload_with_chunks(
            s, user_id=user_a, filename="report.pdf", content_type="application/pdf", size_bytes=80,
            chunks=[{"content": "a2 p1", "chunk_index": 0, "page_number": 1}],
        )
        up_b1 = await repo.create_upload_with_chunks(
            s, user_id=user_b, filename="report.pdf", content_type="application/pdf", size_bytes=50,
            chunks=[{"content": "b1 p1", "chunk_index": 0, "page_number": 1}],
        )
        # Legacy chunk with NULL upload_id preserved alongside new uploads (BAC-030.8).
        legacy = Document(
            id=uuid4(), user_id=user_a, upload_id=None, filename="report.pdf",
            content="legacy chunk", chunk_index=0, page_number=None, embedding=None,
        )
        s.add(legacy)
        await s.commit()
        a1_id, a2_id, b1_id, legacy_id = up_a1.id, up_a2.id, up_b1.id, legacy.id

    # Cross-tenant composite FK violation rejected by PostgreSQL (BAC-030.3).
    async with setup_and_teardown_db() as s:
        s.add(Document(
            id=uuid4(), user_id=user_b, upload_id=a1_id, filename="evil.pdf",
            content="cross tenant", chunk_index=9, page_number=1,
        ))
        with pytest.raises(IntegrityError):
            await s.flush()
        await s.rollback()

    # Nonexistent parent upload_id rejected by PostgreSQL.
    async with setup_and_teardown_db() as s:
        s.add(Document(
            id=uuid4(), user_id=user_a, upload_id=uuid4(), filename="orphan.pdf",
            content="missing parent", chunk_index=0, page_number=1,
        ))
        with pytest.raises(IntegrityError):
            await s.flush()
        await s.rollback()

    # Ownership-scoped repository methods deny cross-tenant read/list/delete.
    async with setup_and_teardown_db() as s:
        assert await repo.get_upload_by_id(s, id=a1_id, user_id=user_b) is None
        assert await repo.delete_upload(s, id=a1_id, user_id=user_b) is False
        assert await repo.count_uploads(s, user_id=user_a) == 2
        assert await repo.count_uploads(s, user_id=user_b) == 1
        expected_order = sorted([(a1_id, 2), (a2_id, 1)], key=lambda item: item[0])
        page_a = await repo.list_uploads(s, user_id=user_a, limit=10, offset=0)
        assert [(u.id, c) for u, c in page_a] == expected_order
        page_a_off = await repo.list_uploads(s, user_id=user_a, limit=1, offset=1)
        assert [(u.id, c) for u, c in page_a_off] == [expected_order[1]]

        # Deleting one upload cascades only to its own chunks; sibling, other tenant, and legacy survive.
        assert await repo.delete_upload(s, id=a1_id, user_id=user_a) is True
        await s.commit()

    async with setup_and_teardown_db() as s:
        assert await s.get(DocumentUpload, a1_id) is None
        assert await s.get(DocumentUpload, a2_id) is not None
        assert await s.get(DocumentUpload, b1_id) is not None
        assert await s.get(Document, legacy_id) is not None
        assert await s.scalar(select(func.count(Document.id)).where(Document.upload_id == a1_id)) == 0
        assert await s.scalar(select(func.count(Document.id)).where(Document.upload_id == a2_id)) == 1
        assert await s.scalar(select(func.count(Document.id)).where(Document.upload_id == b1_id)) == 1


async def test_atomic_commit_rollback_and_constraints(setup_and_teardown_db):
    async with setup_and_teardown_db() as s:
        user_id = await _make_user(s)
        await s.commit()

    # Successful atomic commit persists parent + chunks together with NULL embeddings (BAC-030.6).
    async with setup_and_teardown_db() as s:
        up = await repo.create_upload_with_chunks(
            s, user_id=user_id, filename="notes.md", content_type="text/markdown", size_bytes=42,
            chunks=[
                {"content": "chunk 0", "chunk_index": 0, "page_number": None},
                {"content": "chunk 1", "chunk_index": 1, "page_number": None},
            ],
        )
        await s.commit()
        up_id = up.id

    async with setup_and_teardown_db() as s:
        chunks = (await s.scalars(
            select(Document).where(Document.upload_id == up_id).order_by(Document.chunk_index)
        )).all()
        assert [c.chunk_index for c in chunks] == [0, 1]
        assert all(c.embedding is None and c.page_number is None for c in chunks)

    # Duplicate chunk_index within one upload rolls back parent and chunks atomically (BAC-030.5, BAC-030.7).
    async with setup_and_teardown_db() as s:
        with pytest.raises(IntegrityError):
            await repo.create_upload_with_chunks(
                s, user_id=user_id, filename="bad.txt", content_type="text/plain", size_bytes=10,
                chunks=[
                    {"content": "first", "chunk_index": 0},
                    {"content": "dup", "chunk_index": 0},
                ],
            )
        await s.rollback()

    async with setup_and_teardown_db() as s:
        assert await repo.count_uploads(s, user_id=user_id) == 1
        assert await s.scalar(select(func.count(Document.id)).where(Document.user_id == user_id)) == 2

    # Invalid page_number and negative size_bytes rejected by DB check constraints.
    async with setup_and_teardown_db() as s:
        s.add(Document(
            id=uuid4(), user_id=user_id, upload_id=up_id, filename="notes.md",
            content="bad page", chunk_index=2, page_number=0,
        ))
        with pytest.raises(IntegrityError):
            await s.flush()
        await s.rollback()

    async with setup_and_teardown_db() as s:
        s.add(DocumentUpload(
            id=uuid4(), user_id=user_id, filename="neg.txt", content_type="text/plain", size_bytes=-1,
        ))
        with pytest.raises(IntegrityError):
            await s.flush()
        await s.rollback()

    # Multiple legacy rows with NULL upload_id and identical chunk_index=0 remain allowed (BAC-030.8).
    async with setup_and_teardown_db() as s:
        for i in range(2):
            s.add(Document(
                id=uuid4(), user_id=user_id, upload_id=None, filename="old.txt",
                content=f"old {i}", chunk_index=0, page_number=None,
            ))
        await s.commit()
        assert await s.scalar(select(func.count(Document.id)).where(Document.upload_id.is_(None))) == 2
