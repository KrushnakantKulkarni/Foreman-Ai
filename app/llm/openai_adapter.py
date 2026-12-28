"""
OpenAI adapter for the LLM gateway.

This module provides a concrete implementation of the LLMGateway Protocol
using the official OpenAI Python SDK. It translates between our universal
LLMRequest/LLMResponse models and OpenAI's native API format.
"""

from openai import (
    AsyncOpenAI,
    APIError,
    AuthenticationError as OpenAIAuthError,
    RateLimitError as OpenAIRateLimitError,
    APITimeoutError as OpenAITimeoutError,
)

from app.core.budget import dispatch_chat
from app.llm.models import (
    LLMRequest,
    LLMResponse,
    Usage,
    LLMError,
    RateLimitError,
    AuthenticationError,
    TimeoutError,
)


class OpenAIAdapter:
    """
    Concrete LLMGateway implementation for OpenAI.
    
    Translates our universal LLMRequest/LLMResponse into OpenAI's
    chat.completions.create() API and back.
    
    Satisfies the LLMGateway Protocol via structural subtyping:
    any code that depends on LLMGateway can use this adapter
    without knowing it's specifically OpenAI.
    """

    def __init__(self, api_key: str, base_url: str | None = None) -> None:
        """
        Initialize the OpenAI adapter.
        
        Args:
            api_key: OpenAI API key (or compatible provider key)
            base_url: Optional custom base URL (e.g., for Azure OpenAI or proxies)
        """
        kwargs: dict = {"api_key": api_key, "max_retries": 0}
        if base_url is not None:
            kwargs["base_url"] = base_url
        
        self._client = AsyncOpenAI(**kwargs)

    async def aclose(self) -> None:
        await self._client.close()

    async def chat(self, request: LLMRequest) -> LLMResponse:
        """
        Send a chat completion request to OpenAI.
        
        Translates our LLMRequest into OpenAI's API format, calls the API,
        and translates the response back into our LLMResponse.
        
        Raises:
            RateLimitError: When OpenAI returns 429
            AuthenticationError: When OpenAI returns 401
            TimeoutError: When the request times out
            LLMError: For any other OpenAI API errors
        """
        # Convert our Message models to OpenAI's dict format
        messages = [
            {"role": msg.role, "content": msg.content}
            for msg in request.messages
        ]
        
        try:
            response = await dispatch_chat(self._client.chat.completions, "openai", {
                "model": request.model, "messages": messages,
                "temperature": request.temperature, "max_tokens": request.max_tokens,
            })
        except OpenAIRateLimitError:
            raise RateLimitError("provider_rate_limited") from None
        except OpenAIAuthError:
            raise AuthenticationError("provider_authentication_failed") from None
        except OpenAITimeoutError:
            raise TimeoutError("provider_timeout") from None
        except APIError:
            raise LLMError("provider_unavailable") from None
        
        # Extract the response content
        choice = response.choices[0]
        content = choice.message.content or ""
        
        # Extract usage statistics
        usage_data = response.usage
        if usage_data is None:
            usage = Usage(prompt_tokens=0, completion_tokens=0, total_tokens=0)
        else:
            usage = Usage(
                prompt_tokens=usage_data.prompt_tokens or 0,
                completion_tokens=usage_data.completion_tokens or 0,
                total_tokens=usage_data.total_tokens or 0,
            )
        
        return LLMResponse(
        content=content,
        model=response.model,
        usage=usage,
        provider="openai",
        )
