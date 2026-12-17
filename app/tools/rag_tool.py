"""
RAG (Retrieval-Augmented Generation) tool for semantic document search.

This module provides a tool that searches user-uploaded documents using
vector embeddings. CRITICAL: All queries are filtered by user_id at the
SQL level to prevent cross-tenant data leakage.
"""

import uuid
from typing import Callable, Awaitable
from dataclasses import dataclass

import numpy as np
from openai import AsyncOpenAI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Document


@dataclass
class DocumentChunk:
    """A chunk of a document with its similarity score."""
    id: uuid.UUID
    filename: str
    content: str
    chunk_index: int
    similarity_score: float


EmbedderFn = Callable[[str], Awaitable[list[float]]]


class RAGTool:
    """
    RAG tool for semantic document search.
    CRITICAL: All queries are filtered by user_id at the SQL level.
    """
    
    def __init__(
        self,
        api_key: str,
        embedder: EmbedderFn | None = None,
    ) -> None:
        self._client = AsyncOpenAI(api_key=api_key)
        
        if embedder is not None:
            self._embedder = embedder
        else:
            async def default_embed(query: str) -> list[float]:
                response = await self._client.embeddings.create(
                    model="text-embedding-3-small",
                    input=query,
                )
                return response.data[0].embedding
            self._embedder = default_embed
    
    async def search_documents(
        self,
        query: str,
        user_id: uuid.UUID,
        session: AsyncSession,
        limit: int = 5,
    ) -> list[DocumentChunk]:
        """
        Search documents by semantic similarity.
        CRITICAL: The SQL query filters by user_id at the database level.
        """
        # 1. Convert query to embedding vector
        query_embedding = await self._embedder(query)
        query_vector = np.array(query_embedding, dtype=np.float32).tolist()
        
        # 2. Execute SQL with user_id filter (SECURITY CRITICAL)
        sql = text("""
            SELECT id, filename, content, chunk_index,
                   embedding <=> CAST(:query_embedding AS vector) AS distance
            FROM documents
            WHERE user_id = :current_user_id
              AND embedding IS NOT NULL
            ORDER BY distance ASC
            LIMIT :limit
        """)
        
        result = await session.execute(sql, {
            "query_embedding": query_vector,
            "current_user_id": user_id,
            "limit": limit,
        })
        rows = result.all()
        
        # 3. Convert to DocumentChunk objects
        chunks = []
        for row in rows:
            similarity = 1.0 - float(row.distance)
            chunks.append(
                DocumentChunk(
                    id=row.id,
                    filename=row.filename,
                    content=row.content,
                    chunk_index=row.chunk_index,
                    similarity_score=similarity,
                )
            )
        
        return chunks