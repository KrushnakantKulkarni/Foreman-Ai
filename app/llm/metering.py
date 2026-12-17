"""
Metering wrapper for LLM gateway calls.

Intercepts LLM responses, calculates estimated cost, and writes
a UsageLog entry to the database. Designed to be resilient:
logging failures do not crash the LLM call.
"""

import uuid
import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.llm.gateway import LLMGateway
from app.llm.models import LLMRequest, LLMResponse
from app.llm.pricing import calculate_cost
from app.db.models import UsageLog

logger = structlog.get_logger()


async def metered_chat(
    gateway: LLMGateway,
    request: LLMRequest,
    session: AsyncSession,
    user_id: uuid.UUID,
    provider: str,
    agent_id: uuid.UUID | None = None,
) -> LLMResponse:
    """Execute an LLM request and record usage on a best-effort basis."""

    response = await gateway.chat(request)
    provider = response.provider or provider

    cost = calculate_cost(
        provider=provider,
        model=response.model,
        input_tokens=response.usage.prompt_tokens,
        output_tokens=response.usage.completion_tokens,
    )

    try:
        async with session.begin_nested():
            log_entry = UsageLog(
                user_id=user_id,
                agent_id=agent_id,
                provider=provider,
                model=response.model,
                input_tokens=response.usage.prompt_tokens,
                output_tokens=response.usage.completion_tokens,
                cost_usd=cost,
            )
            session.add(log_entry)
            await session.flush()

    except Exception as e:
        logger.error(
            "metering_db_write_failed",
            user_id=str(user_id),
            provider=provider,
            model=response.model,
            error_type=type(e).__name__,
        )

    return response