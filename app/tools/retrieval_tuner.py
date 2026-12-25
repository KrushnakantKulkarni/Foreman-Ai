"""Hybrid retrieval with cosine eligibility and reciprocal rank fusion ranking."""

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.tools.retrieval_config import RetrievalConfig
from app.tools.rag_tool import DocumentChunk, EmbedderFn, eligible_source_sql, validate_embedding, validate_query

RRF_K = 60


async def hybrid_search(
    query: str,
    user_id: uuid.UUID,
    session: AsyncSession,
    config: RetrievalConfig,
    embedder: EmbedderFn,
) -> list[DocumentChunk]:
    validate_query(query)
    if not isinstance(user_id, uuid.UUID):
        raise ValueError("invalid user_id")
    if not isinstance(config, RetrievalConfig):
        raise ValueError("invalid retrieval configuration")
    vector = await embedder(query)
    validate_embedding(vector)
    vector_text = str(vector)
    fetch_limit = config.top_k * 2
    eligible = eligible_source_sql()
    vector_sql = text(f"""
        SELECT d.id, d.upload_id, COALESCE(u.filename, d.filename) AS filename,
               d.content, d.chunk_index, d.page_number,
               1.0 - (d.embedding <=> CAST(:query_embedding AS vector)) AS similarity
        FROM documents d
        LEFT JOIN document_uploads u ON u.id = d.upload_id AND u.user_id = d.user_id
        WHERE d.user_id = :current_user_id AND d.embedding IS NOT NULL
          AND {eligible}
          AND d.embedding <=> CAST(:query_embedding AS vector) BETWEEN 0 AND 2
          AND 1.0 - (d.embedding <=> CAST(:query_embedding AS vector)) >= :threshold
        ORDER BY similarity DESC, d.id ASC
        LIMIT :limit
    """)
    keyword_sql = text(f"""
        SELECT d.id, d.upload_id, COALESCE(u.filename, d.filename) AS filename,
               d.content, d.chunk_index, d.page_number,
               ts_rank(to_tsvector('english', d.content), plainto_tsquery('english', :query)) AS keyword_rank,
               1.0 - (d.embedding <=> CAST(:query_embedding AS vector)) AS similarity
        FROM documents d
        LEFT JOIN document_uploads u ON u.id = d.upload_id AND u.user_id = d.user_id
        WHERE d.user_id = :current_user_id AND d.embedding IS NOT NULL
          AND {eligible}
          AND d.embedding <=> CAST(:query_embedding AS vector) BETWEEN 0 AND 2
          AND 1.0 - (d.embedding <=> CAST(:query_embedding AS vector)) >= :threshold
          AND to_tsvector('english', d.content) @@ plainto_tsquery('english', :query)
        ORDER BY keyword_rank DESC, d.id ASC
        LIMIT :limit
    """)
    params = {
        "query": query, "query_embedding": vector_text, "current_user_id": user_id,
        "threshold": config.threshold, "limit": fetch_limit,
    }
    vector_rows = (await session.execute(vector_sql, params)).all() if config.vector_weight else []
    keyword_rows = (await session.execute(keyword_sql, params)).all() if config.keyword_weight else []
    vector_ranks = {row.id: rank for rank, row in enumerate(vector_rows, 1)}
    keyword_ranks = {row.id: rank for rank, row in enumerate(keyword_rows, 1)}
    rows = {row.id: row for row in vector_rows}
    rows.update({row.id: row for row in keyword_rows})
    scores = {
        chunk_id: config.vector_weight / (RRF_K + vector_ranks[chunk_id]) if chunk_id in vector_ranks else 0.0
        for chunk_id in rows
    }
    for chunk_id in rows:
        if chunk_id in keyword_ranks:
            scores[chunk_id] += config.keyword_weight / (RRF_K + keyword_ranks[chunk_id])
    ordered = sorted(rows, key=lambda chunk_id: (-scores[chunk_id], chunk_id.int))[:config.top_k]
    return [DocumentChunk(
        id=chunk_id, filename=rows[chunk_id].filename, content=rows[chunk_id].content,
        chunk_index=rows[chunk_id].chunk_index, similarity_score=float(rows[chunk_id].similarity),
        upload_id=rows[chunk_id].upload_id, page_number=rows[chunk_id].page_number,
        rrf_score=scores[chunk_id],
    ) for chunk_id in ordered]
