"""Tenant scoped document retrieval using the shared embedding provider."""

import math
import uuid
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.llm.embeddings import BatchUsage, embed_texts


@dataclass
class DocumentChunk:
    """A retrieved chunk and authoritative source identity."""

    id: uuid.UUID
    filename: str
    content: str
    chunk_index: int
    similarity_score: float
    chunk_id: uuid.UUID = field(init=False)
    upload_id: uuid.UUID | None = None
    page_number: int | None = None
    rrf_score: float | None = None

    def __post_init__(self) -> None:
        self.chunk_id = self.id


EmbedderFn = Callable[[str], Awaitable[list[float]]]


def validate_query(query: str) -> None:
    if not isinstance(query, str) or not query.strip() or len(query) > 1000:
        raise ValueError("query must be non-empty and at most 1000 characters")


def validate_embedding(vector: list[float]) -> None:
    if (not isinstance(vector, list) or len(vector) != 1536
            or any(type(value) not in (int, float) or not math.isfinite(value) for value in vector)
            or not any(vector)):
        raise ValueError("invalid query embedding")


def eligible_source_sql() -> str:
    return "(d.upload_id IS NULL OR (u.id IS NOT NULL AND u.status = 'ready' AND u.embedding_model = 'text-embedding-3-small'))"


class RAGTool:
    """Semantic search over eligible chunks owned by the authenticated user."""

    def __init__(self, api_key: str, embedder: EmbedderFn | None = None) -> None:
        self._api_key = api_key
        self._embedder = embedder

    async def _embed(self, query: str, usage: list[BatchUsage] | None = None) -> list[float]:
        validate_query(query)
        if self._embedder is not None:
            vector = await self._embedder(query)
        else:
            kwargs = {"usage": usage} if usage is not None else {}
            vector = (await embed_texts([query], api_key=self._api_key, **kwargs))[0]
        validate_embedding(vector)
        return vector

    async def search_documents(
        self, query: str, user_id: uuid.UUID, session: AsyncSession, limit: int = 5,
        *, usage: list[BatchUsage] | None = None,
    ) -> list[DocumentChunk]:
        if not isinstance(user_id, uuid.UUID):
            raise ValueError("invalid user_id")
        if type(limit) is not int or not 1 <= limit <= 10:
            raise ValueError("limit must be an integer between 1 and 10")
        query_embedding = await self._embed(query, usage)
        sql = text(f"""
            SELECT d.id, d.upload_id, COALESCE(u.filename, d.filename) AS filename,
                   d.content, d.chunk_index, d.page_number,
                   1.0 - (d.embedding <=> CAST(:query_embedding AS vector)) AS similarity
            FROM documents d
            LEFT JOIN document_uploads u ON u.id = d.upload_id AND u.user_id = d.user_id
            WHERE d.user_id = :current_user_id AND d.embedding IS NOT NULL
              AND {eligible_source_sql()}
              AND d.embedding <=> CAST(:query_embedding AS vector) BETWEEN 0 AND 2
              AND 1.0 - (d.embedding <=> CAST(:query_embedding AS vector)) >= 0.30
            ORDER BY similarity DESC, d.id ASC
            LIMIT :limit
        """)
        result = await session.execute(sql, {
            "query_embedding": str(query_embedding), "current_user_id": user_id, "limit": limit,
        })
        return [DocumentChunk(
            id=row.id, filename=row.filename, content=row.content, chunk_index=row.chunk_index,
            similarity_score=float(row.similarity), upload_id=row.upload_id, page_number=row.page_number,
        ) for row in result.all()]
