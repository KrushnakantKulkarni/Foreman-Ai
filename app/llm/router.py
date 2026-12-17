"""
LLM Router with primary/fallback failover.
"""

import structlog

from app.llm.gateway import LLMGateway
from app.llm.models import (
    LLMRequest,
    LLMResponse,
    RateLimitError,
    TimeoutError,
)


logger = structlog.get_logger()

_RETRYABLE_ERRORS: tuple[type[Exception], ...] = (
    RateLimitError,
    TimeoutError,
)


class Router:
    """
    Routes requests to a primary adapter and falls back
    to a secondary adapter on transient errors.

    Retryable: RateLimitError, TimeoutError.
    Non-retryable: AuthenticationError, generic LLMError.

    Implements LLMGateway through structural subtyping
    and supports nested routers for N-provider failover.
    """

    def __init__(
        self,
        primary: LLMGateway,
        fallback: LLMGateway,
        fallback_model: str | None = None,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._fallback_model = fallback_model

    async def chat(self, request: LLMRequest) -> LLMResponse:
        """
        Try the primary adapter first.

        On retryable errors, call the fallback exactly once.
        Non-retryable errors propagate immediately.
        If fallback fails, its exception propagates.
        """
        try:
            return await self._primary.chat(request)

        except _RETRYABLE_ERRORS as exc:
            logger.warning(
                "llm_primary_failed_retryable",
                error_type=type(exc).__name__,
                action="trying_fallback",
            )

            fallback_request = request

            if self._fallback_model is not None:
                fallback_request = request.model_copy(
                    update={"model": self._fallback_model}
                )

            return await self._fallback.chat(fallback_request)