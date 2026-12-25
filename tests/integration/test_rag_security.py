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
from app.db.models import Document, User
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
    assert "WHERE user_id = :current_user_id" in source, \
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


async def test_hybrid_requires_embeddings_and_excludes_deleted_upload(client, db_session, user_a, user_b):
    from uuid import UUID

    from sqlalchemy import update

    from app.auth.tokens import create_access_token
    from app.db.models import User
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
    for upload_id, user_id in ((own, user_a), (foreign, user_b)):
        await db_session.execute(update(Document).where(
            Document.upload_id == upload_id, Document.user_id == user_id,
        ).values(embedding=await mock_embedder("alpha secret phrase")))
    await db_session.commit()

    async def search():
        return await hybrid_search("alpha secret phrase", user_a, db_session,
                                   RetrievalConfig(top_k=10, threshold=0.0), mock_embedder)

    assert [chunk.filename for chunk in await search()] == ["embedded.txt"]
    await db_session.rollback()
    deleted = await client.delete(f"/documents/{own}", headers={"Authorization": f"Bearer {create_access_token(user_a)}"})
    assert deleted.status_code == 204
    assert await search() == []
