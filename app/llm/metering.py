"""
Metering wrapper for LLM gateway calls.

Intercepts LLM responses, calculates estimated cost, and writes
a UsageLog entry to the database. Designed to be resilient:
logging failures do not crash the LLM call.
"""

import asyncio
import uuid
import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.llm.gateway import LLMGateway
from app.llm.models import LLMRequest, LLMResponse
from app.llm.pricing import calculate_cost
from app.db.models import UsageLog
from app.db.session import AsyncSessionLocal
from app.documents.ingestion import wait_for_cleanup
from app.llm.embeddings import MODEL, BatchUsage

logger = structlog.get_logger()
WRITE_TIMEOUT = 10
MAX_INPUT_TOKENS = 2**31 - 1


async def _record_usage(*, user_id, agent_id, provider, model, input_tokens, output_tokens) -> bool:
    """Return whether the independent session was safely closed."""
    usage_session = None
    closed = True

    async def close_session():
        try:
            await usage_session.close()
        except (Exception, asyncio.CancelledError):
            logger.error("metering_cleanup_unconfirmed")
            return False
        return True

    try:
        async with asyncio.timeout(WRITE_TIMEOUT):
            usage_session = AsyncSessionLocal()
            usage_session.add(UsageLog(
                user_id=user_id, agent_id=agent_id, provider=provider, model=model,
                input_tokens=input_tokens, output_tokens=output_tokens,
                cost_usd=calculate_cost(provider, model, input_tokens, output_tokens),
            ))
            await usage_session.commit()
    except Exception as exc:
        logger.warning("metering_db_write_failed", error_type=type(exc).__name__)
    finally:
        if usage_session is not None:
            closed = await wait_for_cleanup(asyncio.create_task(close_session()))
    return closed


async def record_embedding_usage(
    usage: list[BatchUsage], *, user_id: uuid.UUID, agent_id: uuid.UUID | None = None,
) -> bool:
    known = []
    for batch in usage:
        prompt, total = batch.prompt_tokens, batch.total_tokens
        prompt = prompt if type(prompt) is int and prompt >= 0 else None
        total = total if type(total) is int and total >= 0 else None
        if prompt is not None and total is not None and prompt != total:
            logger.warning("embedding_usage_conflicting_counts")
            continue
        count = prompt if prompt is not None else total
        if count is not None:
            known.append(count)
    if not known:
        return True
    tokens = sum(known)
    if tokens > MAX_INPUT_TOKENS:
        logger.warning("embedding_usage_exceeds_storage_range")
        return True
    return await _record_usage(
        user_id=user_id, agent_id=agent_id, provider="openai", model=MODEL,
        input_tokens=tokens, output_tokens=0,
    )


async def metered_chat(
    gateway: LLMGateway,
    request: LLMRequest,
    session: AsyncSession | None,
    user_id: uuid.UUID,
    provider: str,
    agent_id: uuid.UUID | None = None,
) -> LLMResponse:
    """Execute an LLM request and record usage on a best-effort basis."""

    response = await gateway.chat(request)
    await _record_usage(
        user_id=user_id, agent_id=agent_id, provider=response.provider or provider,
        model=response.model,
        input_tokens=response.usage.prompt_tokens,
        output_tokens=response.usage.completion_tokens,
    )

    return response
