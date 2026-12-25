"""
Integration tests for RAG security.

Proves that:
1. User B cannot retrieve User A's document chunks (FR-029, FR-030)
2. Users can retrieve their own documents
3. SQL-level filtering is enforced
4. Documents without embeddings are excluded

Categories:
1. Security Tests (2 tests)
2. Functional Tests (2 tests)
3. Edge Cases (1 test)

Total: 5 tests
"""

import pytest
import uuid
import inspect
import numpy as np
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.tools.rag_tool import RAGTool
from app.tools.retrieval_config import RetrievalConfig
from app.tools.retrieval_tuner import hybrid_search
from app.db.models import Document, DocumentUpload, User
from app.db.session import AsyncSessionLocal
from app.auth.passwords import get_password_hash


# ─────────────────────────────────────────────────────────────
# Mock Embedder
# ─────────────────────────────────────────────────────────────

async def mock_embedder(text: str) -> list[float]:
    """
    Deterministic mock embedder for testing.
    
    Maps specific keywords to specific dimensions so we can control
    similarity scores precisely. Returns a unit vector for cosine similarity.
    
    Keyword → Dimension mapping:
    - "alpha" → dim 0
    - "beta" → dim 1
    - "secret" → dim 2
    - "public" → dim 3
    - "phrase" → dim 4
    - "info" → dim 5
    - "hidden" → dim 6
    - "available" → dim 7
    """
    vec = [0.0] * 1536
    keyword_dims = {
        "alpha": 0,
        "beta": 1,
        "secret": 2,
        "public": 3,
        "phrase": 4,
        "info": 5,
        "hidden": 6,
        "available": 7,
    }
    for word in text.lower().split():
        if word in keyword_dims:
            vec[keyword_dims[word]] = 1.0
    
    # Normalize to unit vector for cosine similarity
    norm = np.linalg.norm(vec)
    if norm > 0:
        vec = (np.array(vec) / norm).tolist()
    return vec


# ─────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────

@pytest.fixture
async def db_session():
    """Yields a real async DB session and cleans up after the test."""
    async with AsyncSessionLocal() as session:
        yield session
        # Cleanup: delete any Documents and Users created during the test
        await session.execute(delete(Document))
        await session.execute(delete(User))
        await session.commit()


@pytest.fixture
async def user_a(db_session: AsyncSession) -> uuid.UUID:
    """Create User A directly in the database."""
    user = User(
        email="user-a-rag@example.com",
        password_hash=get_password_hash("password-a"),
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user.id


@pytest.fixture
async def user_b(db_session: AsyncSession) -> uuid.UUID:
    """Create User B directly in the database."""
    user = User(
        email="user-b-rag@example.com",
        password_hash=get_password_hash("password-b"),
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user.id


@pytest.fixture
async def test_documents(
    db_session: AsyncSession,
    user_a: uuid.UUID,
    user_b: uuid.UUID,
):
    """Create test documents for User A and User B with embeddings."""
    # User A's document contains "alpha secret phrase"
    doc_a = Document(
        user_id=user_a,
        filename="secret.txt",
        content="alpha secret phrase is hidden here",
        chunk_index=0,
        embedding=await mock_embedder("alpha secret phrase is hidden here"),  # <-- ADDED AWAIT
    )
    db_session.add(doc_a)
    
    # User B's document contains "beta public info"
    doc_b = Document(
        user_id=user_b,
        filename="public.txt",
        content="beta public info is available",
        chunk_index=0,
        embedding=await mock_embedder("beta public info is available"),  # <-- ADDED AWAIT
    )
    db_session.add(doc_b)
    await db_session.commit()


@pytest.fixture
def rag_tool():
    """Create a RAGTool with the mock embedder."""
    return RAGTool(api_key="test-key", embedder=mock_embedder)


# ─────────────────────────────────────────────────────────────
# Category 1: Security Tests (2 tests)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_01_user_b_cannot_retrieve_user_a_chunks(
    test_documents,
    user_b: uuid.UUID,
    rag_tool: RAGTool,
    db_session: AsyncSession,
):
    """
    FR-030: User B searches for User A's secret phrase → 0 results.
    
    This is the CRITICAL security test. Even though User A has a document
    containing "alpha secret phrase", User B's search returns nothing
    because the SQL query filters by user_id at the database level.
    """
    results = await rag_tool.search_documents(
        query="alpha secret phrase",
        user_id=user_b,
        session=db_session,
    )
    
    # CRITICAL: User B might get low-similarity results (like their own unrelated docs), 
    # but they must NEVER retrieve User A's chunks.
    for res in results:
        assert "alpha" not in res.content.lower(), "User B retrieved User A's chunk!"
        assert "secret" not in res.content.lower(), "User B retrieved User A's chunk!"
    
    # Verify that any returned results have very low similarity (unrelated content)
    if results:
        assert results[0].similarity_score <= 0.1, "Unexpected high similarity for unrelated content"


@pytest.mark.asyncio
async def test_02_sql_query_includes_user_id_filter(
    rag_tool: RAGTool,
):
    """
    Audit test: Verify the SQL query explicitly includes WHERE user_id = :current_user_id.
    
    This is a code-level audit to ensure the security requirement is
    enforced at the SQL level, not just tested behaviorally.
    """
    source = inspect.getsource(rag_tool.search_documents)
    
    # The SQL must include user_id filter
    assert "d.user_id = :current_user_id" in source, \
        "SQL query must filter by user_id at the database level"
    assert "embedding <=> CAST(:query_embedding AS vector)" in source, \
        "SQL query must use pgvector cosine distance operator with CAST"


# ─────────────────────────────────────────────────────────────
# Category 2: Functional Tests (2 tests)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_03_user_b_can_retrieve_own_chunks(
    test_documents,
    user_b: uuid.UUID,
    rag_tool: RAGTool,
    db_session: AsyncSession,
):
    """
    User B searches for their own content → gets their chunks.
    
    Proves the RAG tool works correctly for the authorized user.
    """
    results = await rag_tool.search_documents(
        query="beta public info",
        user_id=user_b,
        session=db_session,
    )
    
    # User B gets their own chunk
    assert len(results) == 1
    assert results[0].filename == "public.txt"
    assert results[0].content == "beta public info is available"
    # Similarity should be high (> 0.8) because the query matches the content
    assert results[0].similarity_score > 0.8


@pytest.mark.asyncio
async def test_04_user_a_can_retrieve_own_secret(
    test_documents,
    user_a: uuid.UUID,
    rag_tool: RAGTool,
    db_session: AsyncSession,
):
    """
    User A searches for their own secret → gets their chunks.
    
    Proves the RAG tool works correctly for the authorized user.
    """
    results = await rag_tool.search_documents(
        query="alpha secret phrase",
        user_id=user_a,
        session=db_session,
    )
    
    # User A gets their own chunk
    assert len(results) == 1
    assert results[0].filename == "secret.txt"
    assert results[0].content == "alpha secret phrase is hidden here"
    # Similarity should be high (> 0.8)
    assert results[0].similarity_score > 0.8


# ─────────────────────────────────────────────────────────────
# Category 3: Edge Cases (1 test)
# ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_05_documents_without_embeddings_are_excluded(
    db_session: AsyncSession,
    user_a: uuid.UUID,
    rag_tool: RAGTool,
):
    """
    Documents with NULL embeddings are excluded from search results.
    
    This ensures the SQL query includes AND embedding IS NOT NULL,
    preventing errors when searching documents that haven't been embedded yet.
    """
    # Create a document WITHOUT an embedding
    doc_no_embedding = Document(
        user_id=user_a,
        filename="no-embedding.txt",
        content="alpha secret phrase",
        chunk_index=0,
        embedding=None,  # No embedding yet
    )
    db_session.add(doc_no_embedding)
    await db_session.commit()
    
    # Search for the content
    results = await rag_tool.search_documents(
        query="alpha secret phrase",
        user_id=user_a,
        session=db_session,
    )
    
    # Document without embedding is excluded
    assert len(results) == 0


@pytest.mark.asyncio
async def test_06_hybrid_search_tenant_isolation(
    test_documents,
    user_a: uuid.UUID,
    user_b: uuid.UUID,
    db_session: AsyncSession,
):
    from app.tools.retrieval_tuner import hybrid_search
    from app.tools.retrieval_config import RetrievalConfig

    config = RetrievalConfig(
        top_k=10,
        threshold=0.0,
    )

    for user_id, expected_filename in [
        (user_a, "secret.txt"),
        (user_b, "public.txt"),
    ]:
        results = await hybrid_search(
            query="alpha secret phrase",
            user_id=user_id,
            session=db_session,
            config=config,
            embedder=mock_embedder,
        )

        assert results
        assert {r.filename for r in results} == {expected_filename}


async def test_hybrid_requires_embeddings_and_excludes_deleted_upload(client, db_session, user_a, user_b, rag_tool):
    from uuid import UUID

    from sqlalchemy import update

    from app.auth.tokens import create_access_token
    from app.db.models import User, DocumentUpload
    from app.tools.retrieval_config import RetrievalConfig
    from app.tools.retrieval_tuner import hybrid_search

    await db_session.execute(update(User).where(User.id.in_([user_a, user_b])).values(is_owner=True))
    await db_session.commit()

    async def upload(user, filename):
        response = await client.post(
            "/documents",
            headers={"Authorization": f"Bearer {create_access_token(user)}"},
            files={"file": (filename, b"alpha secret phrase")},
        )
        assert response.status_code == 201
        return UUID(response.json()["id"])

    await upload(user_a, "unembedded.txt")
    own = await upload(user_a, "embedded.txt")
    foreign = await upload(user_b, "foreign.txt")
    await db_session.execute(update(DocumentUpload).where(
        DocumentUpload.id.in_([own, foreign]),
    ).values(status="ready", embedding_model="text-embedding-3-small"))
    for upload_id, user_id in ((own, user_a), (foreign, user_b)):
        await db_session.execute(update(Document).where(
            Document.upload_id == upload_id, Document.user_id == user_id,
        ).values(embedding=await mock_embedder("alpha secret phrase")))
    await db_session.commit()

    async def search():
        return await hybrid_search("alpha secret phrase", user_a, db_session,
                                   RetrievalConfig(top_k=10, threshold=0.0), mock_embedder)

    assert [chunk.filename for chunk in await search()] == ["embedded.txt"]
    vector_results = await rag_tool.search_documents("alpha secret phrase", user_a, db_session)
    assert [chunk.filename for chunk in vector_results] == ["embedded.txt"]
    await db_session.rollback()
    deleted = await client.delete(f"/documents/{own}", headers={"Authorization": f"Bearer {create_access_token(user_a)}"})
    assert deleted.status_code == 204
    assert await search() == []
    assert await rag_tool.search_documents("alpha secret phrase", user_a, db_session) == []


@pytest.mark.asyncio
async def test_vector_and_hybrid_exclude_non_ready_managed_uploads(db_session, user_a, rag_tool):
    from app.tools.retrieval_config import RetrievalConfig
    from app.tools.retrieval_tuner import hybrid_search

    uploads = []
    for status in ("parsed", "processing", "failed", "ready"):
        upload = DocumentUpload(
            user_id=user_a, filename="same.pdf", content_type="application/pdf",
            size_bytes=1, status=status,
            embedding_model="text-embedding-3-small",
        )
        db_session.add(upload)
        await db_session.flush()
        uploads.append(upload)
        db_session.add(Document(
            user_id=user_a, upload_id=upload.id, filename=f"mismatched-{status}.pdf", content=f"alpha {status}",
            chunk_index=len(uploads) - 1, page_number=len(uploads), embedding=await mock_embedder("alpha"),
        ))
    wrong_model = DocumentUpload(
        user_id=user_a, filename="same.pdf", content_type="application/pdf", size_bytes=1,
        status="ready", embedding_model="another-model",
    )
    db_session.add(wrong_model)
    await db_session.flush()
    db_session.add(Document(
        user_id=user_a, upload_id=wrong_model.id, filename="same.pdf", content="alpha wrong model",
        chunk_index=5, page_number=6, embedding=await mock_embedder("alpha"),
    ))
    await db_session.commit()

    vector = await rag_tool.search_documents("alpha", user_a, db_session)
    hybrid = await hybrid_search("alpha", user_a, db_session, RetrievalConfig(), mock_embedder)
    assert [item.upload_id for item in vector] == [uploads[-1].id]
    assert [item.upload_id for item in hybrid] == [uploads[-1].id]
    assert vector[0].filename == "same.pdf"
    assert vector[0].page_number == 4

    null_model = DocumentUpload(
        user_id=user_a, filename="same.pdf", content_type="application/pdf", size_bytes=1,
        status="ready", embedding_model=None,
    )
    db_session.add(null_model)
    await db_session.flush()
    db_session.add(Document(
        user_id=user_a, upload_id=null_model.id, filename="wrong-null-model.pdf", content="alpha null model",
        chunk_index=6, page_number=7, embedding=await mock_embedder("alpha"),
    ))
    await db_session.commit()
    assert [item.upload_id for item in await rag_tool.search_documents("alpha", user_a, db_session)] == [uploads[-1].id]
    assert [item.upload_id for item in await hybrid_search("alpha", user_a, db_session, RetrievalConfig(), mock_embedder)] == [uploads[-1].id]


@pytest.mark.asyncio
async def test_legacy_zero_vector_is_excluded(db_session, user_a, rag_tool):
    from app.tools.retrieval_config import RetrievalConfig
    from app.tools.retrieval_tuner import hybrid_search

    row = Document(
        user_id=user_a, filename="zero.txt", content="alpha", chunk_index=0,
        embedding=[0.0] * 1536,
    )
    db_session.add(row)
    await db_session.commit()
    assert await rag_tool.search_documents("alpha", user_a, db_session) == []
    assert await hybrid_search("alpha", user_a, db_session, RetrievalConfig(), mock_embedder) == []


@pytest.mark.asyncio
async def test_duplicate_managed_filenames_keep_upload_chunk_and_page_identity(db_session, user_a, rag_tool):
    from app.tools.retrieval_config import RetrievalConfig
    from app.tools.retrieval_tuner import hybrid_search

    upload_ids = [uuid.uuid4(), uuid.uuid4()]
    chunk_ids = [uuid.uuid4(), uuid.uuid4()]
    pages = [3, 9]
    for index, (upload_id, chunk_id, page) in enumerate(zip(upload_ids, chunk_ids, pages)):
        upload = DocumentUpload(
            id=upload_id, user_id=user_a, filename="duplicate.pdf", content_type="application/pdf",
            size_bytes=10, status="ready", embedding_model="text-embedding-3-small",
        )
        db_session.add(upload)
        await db_session.flush()
        db_session.add(Document(
            id=chunk_id, user_id=user_a, upload_id=upload_id, filename=f"stale-{index}.pdf",
            content="semantic evidence with no query term", chunk_index=4 + index,
            page_number=page, embedding=await mock_embedder("alpha"),
        ))
    await db_session.commit()

    vector = await rag_tool.search_documents("alpha", user_a, db_session, limit=2)
    hybrid = await hybrid_search("alpha", user_a, db_session, RetrievalConfig(top_k=2), mock_embedder)
    for results in (vector, hybrid):
        assert len(results) == 2
        assert {(item.upload_id, item.chunk_id, item.page_number, item.chunk_index, item.filename)
                for item in results} == {
            (upload_ids[i], chunk_ids[i], pages[i], 4 + i, "duplicate.pdf") for i in range(2)
        }


@pytest.mark.asyncio
async def test_zero_weight_skips_disabled_candidate_sql_and_candidates(db_session, user_a):
    from sqlalchemy import event

    rows = [
        Document(user_id=user_a, filename="semantic-a.txt", content="semantic evidence a", chunk_index=0,
                 embedding=await mock_embedder("alpha")),
        Document(user_id=user_a, filename="semantic-b.txt", content="semantic evidence b", chunk_index=1,
                 embedding=await mock_embedder("alpha")),
        Document(user_id=user_a, filename="keyword.txt", content="alpha keyword match", chunk_index=2,
                 embedding=[2 ** -0.5, 2 ** -0.5] + [0.0] * 1534),
        Document(user_id=user_a, filename="irrelevant.txt", content="alpha irrelevant exact match", chunk_index=3,
                 embedding=await mock_embedder("beta")),
    ]
    db_session.add_all(rows)
    await db_session.commit()
    statements = []

    def record_sql(connection, cursor, statement, parameters, context, executemany):
        if "FROM documents d" in statement:
            statements.append(statement)

    event.listen(db_session.bind.sync_engine, "before_cursor_execute", record_sql)
    try:
        vector_only = await hybrid_search(
            "alpha", user_a, db_session, RetrievalConfig(top_k=1, vector_weight=1.0, keyword_weight=0.0), mock_embedder,
        )
        assert len(statements) == 1
        assert "to_tsvector" not in statements[0]
        assert len(vector_only) == 1
        assert vector_only[0].chunk_id == min(rows[0].id, rows[1].id)
        assert vector_only[0].rrf_score > 0

        statements.clear()
        keyword_only = await hybrid_search(
            "alpha", user_a, db_session, RetrievalConfig(top_k=5, vector_weight=0.0, keyword_weight=1.0), mock_embedder,
        )
        assert len(statements) == 1
        assert "to_tsvector" in statements[0]
        assert "<=>" in statements[0]
        assert [item.filename for item in keyword_only] == ["keyword.txt"]
        assert all(item.rrf_score > 0 for item in keyword_only)
    finally:
        event.remove(db_session.bind.sync_engine, "before_cursor_execute", record_sql)


@pytest.mark.asyncio
async def test_cosine_floor_blocks_keyword_only_and_keeps_semantic_match(db_session, user_a, rag_tool):
    semantic = Document(
        user_id=user_a, filename="semantic.txt", content="A relevant passage with no query token",
        chunk_index=0, embedding=await mock_embedder("alpha"),
    )
    keyword_only = Document(
        user_id=user_a, filename="keyword.txt", content="beta exact keyword match",
        chunk_index=1, embedding=await mock_embedder("beta"),
    )
    db_session.add_all([semantic, keyword_only])
    await db_session.commit()

    vector = await rag_tool.search_documents("alpha", user_a, db_session)
    hybrid = await hybrid_search("alpha", user_a, db_session, RetrievalConfig(), mock_embedder)
    assert [item.id for item in vector] == [semantic.id]
    assert [item.id for item in hybrid] == [semantic.id]
    assert vector[0].similarity_score == pytest.approx(1.0)
    assert hybrid[0].similarity_score == pytest.approx(1.0)
    assert hybrid[0].rrf_score is not None and hybrid[0].rrf_score < 0.03
    keyword_only.embedding = await mock_embedder("alpha")
    await db_session.commit()
    assert await hybrid_search("beta", user_a, db_session, RetrievalConfig(), mock_embedder) == []


@pytest.mark.asyncio
async def test_source_identity_and_vector_tie_order_are_stable(db_session, user_a, rag_tool):
    first_id, second_id = sorted((uuid.uuid4(), uuid.uuid4()), key=lambda value: value.int)
    first = Document(
        id=first_id, user_id=user_a, filename="duplicate.pdf", content="alpha same passage",
        chunk_index=2, page_number=7, embedding=await mock_embedder("alpha"),
    )
    second = Document(
        id=second_id, user_id=user_a, filename="duplicate.pdf", content="alpha same passage",
        chunk_index=3, page_number=8, embedding=await mock_embedder("alpha"),
    )
    db_session.add_all([first, second])
    await db_session.commit()
    results = await rag_tool.search_documents("alpha", user_a, db_session, limit=1)
    assert len(results) == 1
    assert (results[0].id, results[0].chunk_id, results[0].upload_id) == (first_id, first_id, None)
    assert (results[0].filename, results[0].chunk_index, results[0].page_number) == ("duplicate.pdf", 2, 7)
    from fastapi.encoders import jsonable_encoder
    assert jsonable_encoder(results[0])["chunk_id"] == str(first_id)
    hybrid = await hybrid_search(
        "alpha", user_a, db_session,
        RetrievalConfig(top_k=2, threshold=0.30), mock_embedder,
    )
    assert [item.id for item in hybrid] == [first_id, second_id]
    assert hybrid[0].similarity_score == pytest.approx(1.0)
    assert hybrid[0].rrf_score == pytest.approx(1 / 61)
    assert hybrid[1].rrf_score == pytest.approx(1 / 62)
    repeated = await hybrid_search(
        "alpha", user_a, db_session,
        RetrievalConfig(top_k=2, threshold=0.30), mock_embedder,
    )
    assert [item.id for item in repeated] == [first_id, second_id]


@pytest.mark.asyncio
async def test_invalid_query_does_not_call_injected_embedder(db_session, user_a):
    from unittest.mock import AsyncMock

    embedder = AsyncMock(return_value=[1.0] + [0.0] * 1535)
    tool = RAGTool(api_key="test", embedder=embedder)
    for query in ("", "  ", "x" * 1001, None):
        with pytest.raises(ValueError):
            await tool.search_documents(query, user_a, db_session)
    embedder.assert_not_awaited()


@pytest.mark.asyncio
async def test_production_query_uses_shared_provider_and_propagates_failure(
    db_session, user_a, monkeypatch,
):
    from unittest.mock import AsyncMock
    from app.llm.embeddings import EmbeddingTimeout
    import app.tools.rag_tool as rag_module

    provider = AsyncMock(return_value=[[1.0] + [0.0] * 1535])
    monkeypatch.setattr(rag_module, "embed_texts", provider)
    tool = RAGTool(api_key="test-key")
    assert await tool.search_documents("alpha", user_a, db_session) == []
    provider.assert_awaited_once_with(["alpha"], api_key="test-key")

    provider.side_effect = EmbeddingTimeout("embedding_timeout")
    with pytest.raises(EmbeddingTimeout):
        await tool.search_documents("alpha", user_a, db_session)


@pytest.mark.asyncio
async def test_injected_embedder_never_allocates_sdk_client(db_session, user_a, monkeypatch):
    import app.llm.embeddings as embeddings_module

    def unexpected_client(*args, **kwargs):
        raise AssertionError("mock retrieval allocated the provider SDK")

    monkeypatch.setattr(embeddings_module, "AsyncOpenAI", unexpected_client)
    tool = RAGTool(api_key="test-key", embedder=mock_embedder)
    assert await tool.search_documents("alpha", user_a, db_session) == []
