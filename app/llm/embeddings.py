"""Bounded OpenAI embeddings for a document or a single query."""

import asyncio
import logging
import math
import struct
from dataclasses import dataclass, replace

from openai import APIError, APITimeoutError, AsyncOpenAI

from app.core.budget import BudgetCleanupUnconfirmed, current_operation, reserve, settle, valid_count

logger = logging.getLogger(__name__)

MODEL = "text-embedding-3-small"
DIMENSIONS = 1536
BATCH_SIZE = 64
MAX_BATCHES = 16
BATCH_TIMEOUT = 10
OPERATION_TIMEOUT = 120
_FLOAT32 = struct.Struct(f"={DIMENSIONS}f")


class EmbeddingError(Exception):
    pass


class EmbeddingTimeout(EmbeddingError):
    pass


class EmbeddingCleanupUnconfirmed(EmbeddingError):
    pass


@dataclass(frozen=True)
class BatchUsage:
    prompt_tokens: int | None
    total_tokens: int | None


def _validate_batch(data, count: int) -> list[list[float]]:
    if not isinstance(data, list) or len(data) != count:
        raise EmbeddingError("invalid_embedding_response")
    vectors = {}
    for item in data:
        if not isinstance(item, dict):
            raise EmbeddingError("invalid_embedding_response")
        index = item.get("index")
        values = item.get("embedding")
        if (type(index) is not int or not 0 <= index < count or index in vectors
                or not isinstance(values, list) or len(values) != DIMENSIONS
                or any(type(value) not in (int, float) for value in values)):
            raise EmbeddingError("invalid_embedding_response")
        try:
            vector = _FLOAT32.unpack(_FLOAT32.pack(*values))
        except (OverflowError, struct.error):
            raise EmbeddingError("invalid_embedding_response") from None
        if (not any(vector) or any(not math.isfinite(value) for value in vector)
                or any(original and not stored for original, stored in zip(values, vector))):
            raise EmbeddingError("invalid_embedding_response")
        vectors[index] = list(vector)
    return [vectors[index] for index in range(count)]


def _tokens(usage, name):
    value = usage.get(name) if isinstance(usage, dict) else None
    return value if type(value) is int and value >= 0 else None


async def embed_texts(
    texts: list[str], *, api_key: str | None, usage: list[BatchUsage] | None = None,
    cancelled: asyncio.Event | None = None, deadline: float | None = None,
) -> list[list[float]]:
    if not api_key or not api_key.strip():
        raise EmbeddingError("embedding_provider_unavailable")
    if (not 0 < len(texts) <= BATCH_SIZE * MAX_BATCHES
            or any(not isinstance(value, str) or len(value) > 1000 or not value.strip() for value in texts)):
        raise EmbeddingError("invalid_embedding_input")
    if cancelled is not None and cancelled.is_set():
        raise asyncio.CancelledError

    clock = asyncio.get_running_loop().time
    if deadline is None:
        deadline = clock() + OPERATION_TIMEOUT
    if clock() >= deadline:
        raise EmbeddingTimeout("embedding_timeout")
    stage = current_operation("query", "document")
    client = AsyncOpenAI(api_key=api_key, timeout=BATCH_TIMEOUT, max_retries=0)
    budget_cleanup_error = None
    try:
        vectors = []
        async with asyncio.timeout_at(deadline):
            for start in range(0, len(texts), BATCH_SIZE):
                if clock() >= deadline:
                    raise TimeoutError
                if cancelled is not None and cancelled.is_set():
                    raise asyncio.CancelledError
                batch = texts[start:start + BATCH_SIZE]
                operation = replace(stage, index=start // BATCH_SIZE)
                # Allow for UTF-8 bytes and framing, with a conservative minimum per input.
                estimate = sum(max(1024, len(value.encode()) + 32) for value in batch)
                identity = await reserve(operation, "openai", MODEL, estimate, 0)
                if cancelled is not None and cancelled.is_set():
                    raise asyncio.CancelledError
                remaining = deadline - clock()
                if remaining <= 0:
                    raise TimeoutError
                async with asyncio.timeout(min(BATCH_TIMEOUT, remaining)):
                    response = await client.embeddings.with_raw_response.create(
                        input=batch, model=MODEL, dimensions=DIMENSIONS, encoding_format="float",
                    )
                # SDK model construction can coerce JSON booleans to floats.
                try:
                    payload = response.http_response.json()
                except ValueError:
                    raise EmbeddingError("invalid_embedding_response") from None
                if (not isinstance(payload, dict) or not isinstance(payload.get("model"), str)
                        or payload["model"] != MODEL):
                    raise EmbeddingError("invalid_embedding_response")
                counts = payload.get("usage")
                prompt, total = _tokens(counts, "prompt_tokens"), _tokens(counts, "total_tokens")
                if usage is not None and (prompt is not None or total is not None):
                    usage.append(BatchUsage(prompt, total))
                known = None
                if (type(counts) is dict and counts and counts.keys() <= {"prompt_tokens", "total_tokens"}
                        and all(valid_count(n) and n > 0 for n in counts.values()) and len(set(counts.values())) == 1):
                    known = (next(iter(counts.values())), 0)
                await settle(operation, identity, known)
                vectors.extend(_validate_batch(payload.get("data"), len(batch)))
                if clock() >= deadline:
                    raise TimeoutError
    except BudgetCleanupUnconfirmed as exc:
        budget_cleanup_error = exc
        raise
    except (TimeoutError, APITimeoutError):
        raise EmbeddingTimeout("embedding_timeout") from None
    except APIError:
        raise EmbeddingError("embedding_provider_unavailable") from None
    finally:
        try:
            async with asyncio.timeout(BATCH_TIMEOUT):
                await client.close()
        except (Exception, asyncio.CancelledError):
            if budget_cleanup_error is not None:
                logger.error("Embedding cleanup unconfirmed after budget cleanup failure")
                raise budget_cleanup_error from None
            raise EmbeddingCleanupUnconfirmed("embedding_cleanup_unconfirmed") from None
    if clock() >= deadline:
        raise EmbeddingTimeout("embedding_timeout")
    return vectors
