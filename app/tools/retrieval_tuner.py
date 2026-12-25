"""
Hybrid retrieval with Reciprocal Rank Fusion (RRF).

Combines vector similarity (semantic) with keyword matching (exact)
using the RRF algorithm. This provides better retrieval quality than
vector-only search by catching both semantic and exact matches.

CRITICAL: Both vector and keyword SQL queries filter by user_id
at the database level to prevent cross-tenant data leakage.
"""

import uuid
from typing import Awaitable, Callable

import numpy as np
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.tools.retrieval_config import RetrievalConfig
from app.tools.rag_tool import DocumentChunk, EmbedderFn


# Standard RRF constant (k=60)
RRF_K = 60


async def hybrid_search(
    query: str,
    user_id: uuid.UUID,
    session: AsyncSession,
    config: RetrievalConfig,
    embedder: EmbedderFn,
) -> list[DocumentChunk]:
    """
    Perform hybrid search combining vector similarity and keyword matching.
    """
    fetch_limit = config.top_k * 2
    
    # ─────────────────────────────────────────────────────────
    # Step 1: Vector search (semantic similarity)
    # ─────────────────────────────────────────────────────────
    
    # 1. Convert query to embedding vector
    query_embedding = await embedder(query)
    
    # CRITICAL: Convert the list to a string representation.
    # Postgres vector type natively parses string literals like '[0.1, 0.2, ...]'
    # If we pass a Python list directly, psycopg formats it as an ARRAY, 
    # and CAST(ARRAY AS vector) fails or returns NULL.
    query_embedding_str = str(query_embedding)
    
    vector_sql = text("""
        SELECT id, filename, content, chunk_index,
               embedding <=> CAST(:query_embedding AS vector) AS distance
        FROM documents
        WHERE user_id = :current_user_id
          AND embedding IS NOT NULL
        ORDER BY distance ASC
        LIMIT :limit
    """)
    
    vector_result = await session.execute(vector_sql, {
        "query_embedding": query_embedding_str,  # MUST be a string!
        "current_user_id": user_id,
        "limit": fetch_limit,
    })
    vector_rows = vector_result.all()
    
    # Build dict: {doc_id: (row, rank)} where rank is 1-indexed
    vector_results: dict[uuid.UUID, tuple] = {}
    for rank, row in enumerate(vector_rows, start=1):
        vector_results[row.id] = (row, rank)
    
    # ─────────────────────────────────────────────────────────
    # Step 2: Keyword search (exact matching)
    # ─────────────────────────────────────────────────────────
    keyword_sql = text("""
        SELECT id, filename, content, chunk_index,
               ts_rank(to_tsvector('english', content), plainto_tsquery('english', :query)) AS rank_score
        FROM documents
        WHERE user_id = :current_user_id
          AND embedding IS NOT NULL
          AND to_tsvector('english', content) @@ plainto_tsquery('english', :query)
        ORDER BY rank_score DESC
        LIMIT :limit
    """)
    
    keyword_result = await session.execute(keyword_sql, {
        "query": query,
        "current_user_id": user_id,
        "limit": fetch_limit,
    })
    keyword_rows = keyword_result.all()
    
    # Build dict: {doc_id: (row, rank)} where rank is 1-indexed
    keyword_results: dict[uuid.UUID, tuple] = {}
    for rank, row in enumerate(keyword_rows, start=1):
        keyword_results[row.id] = (row, rank)
    
    # ─────────────────────────────────────────────────────────
    # Step 3: Reciprocal Rank Fusion (RRF)
    # ─────────────────────────────────────────────────────────
    all_doc_ids = set(vector_results.keys()) | set(keyword_results.keys())
    
    rrf_scores: dict[uuid.UUID, float] = {}
    doc_rows: dict[uuid.UUID, tuple] = {}
    
    for doc_id in all_doc_ids:
        vector_rank = vector_results[doc_id][1] if doc_id in vector_results else float('inf')
        keyword_rank = keyword_results[doc_id][1] if doc_id in keyword_results else float('inf')
        
        vector_score = config.vector_weight / (RRF_K + vector_rank) if vector_rank != float('inf') else 0.0
        keyword_score = config.keyword_weight / (RRF_K + keyword_rank) if keyword_rank != float('inf') else 0.0
        
        rrf_scores[doc_id] = vector_score + keyword_score
        
        if doc_id in vector_results:
            doc_rows[doc_id] = vector_results[doc_id][0]
        else:
            doc_rows[doc_id] = keyword_results[doc_id][0]
    
    # ─────────────────────────────────────────────────────────
    # Step 4: Filter by threshold and sort by RRF score
    # ─────────────────────────────────────────────────────────
    filtered_doc_ids = [
        doc_id for doc_id, score in rrf_scores.items()
        if score >= config.threshold
    ]
    
    sorted_doc_ids = sorted(
        filtered_doc_ids,
        key=lambda doc_id: rrf_scores[doc_id],
        reverse=True,
    )
    
    top_doc_ids = sorted_doc_ids[:config.top_k]
    
    # ─────────────────────────────────────────────────────────
    # Step 5: Convert to DocumentChunk objects
    # ─────────────────────────────────────────────────────────
    chunks = []
    for doc_id in top_doc_ids:
        row = doc_rows[doc_id]
        rrf_score = rrf_scores[doc_id]
        
        chunks.append(
            DocumentChunk(
                id=row.id,
                filename=row.filename,
                content=row.content,
                chunk_index=row.chunk_index,
                similarity_score=rrf_score,
            )
        )
    
    return chunks
