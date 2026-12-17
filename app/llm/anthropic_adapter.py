"""
Anthropic adapter for the LLM gateway.

This module provides a concrete implementation of the LLMGateway Protocol
using the official Anthropic Python SDK. It translates between our universal
LLMRequest/LLMResponse models and Anthropic's native API format.
"""

from anthropic import (
    AsyncAnthropic,
    APIError,
    AuthenticationError as AnthropicAuthError,
    RateLimitError as AnthropicRateLimitError,
    APITimeoutError as AnthropicTimeoutError,
)

from app.llm.gateway import LLMGateway
from app.llm.models import (
    LLMRequest,
    LLMResponse,
    Usage,
    LLMError,
    RateLimitError,
    AuthenticationError,
    TimeoutError,
)


class AnthropicAdapter:
    """
    Concrete LLMGateway implementation for Anthropic.
    
    Translates our universal LLMRequest/LLMResponse into Anthropic's
    messages.create() API and back.
    
    Satisfies the LLMGateway Protocol via structural subtyping:
    any code that depends on LLMGateway can use this adapter
    without knowing it's specifically Anthropic.
    """

    def __init__(self, api_key: str, base_url: str | None = None) -> None:
        """
        Initialize the Anthropic adapter.
        
        Args:
            api_key: Anthropic API key
            base_url: Optional custom base URL (e.g., for proxies)
        """
        kwargs: dict = {"api_key": api_key}
        if base_url is not None:
            kwargs["base_url"] = base_url
        
        self._client = AsyncAnthropic(**kwargs)

    async def chat(self, request: LLMRequest) -> LLMResponse:
        """
        Send a chat completion request to Anthropic.
        
        Translates our LLMRequest into Anthropic's API format, calls the API,
        and translates the response back into our LLMResponse.
        
        Raises:
            RateLimitError: When Anthropic returns 429
            AuthenticationError: When Anthropic returns 401
            TimeoutError: When the request times out
            LLMError: For any other Anthropic API errors
        """
        # Extract system message if present (Anthropic separates system from messages)
        system_message = None
        chat_messages = []
        
        for msg in request.messages:
            if msg.role == "system":
                system_message = msg.content
            else:
                # Anthropic uses "user" and "assistant" roles
                chat_messages.append({
                    "role": msg.role,
                    "content": msg.content,
                })
        
        # Build request parameters
        params: dict = {
            "model": request.model,
            "messages": chat_messages,
            "max_tokens": request.max_tokens,
            "temperature": request.temperature,
        }
        
        # Add system message if present
        if system_message is not None:
            params["system"] = system_message
        
        try:
            response = await self._client.messages.create(**params)
        except AnthropicRateLimitError as exc:
            raise RateLimitError(str(exc)) from exc
        except AnthropicAuthError as exc:
            raise AuthenticationError(str(exc)) from exc
        except AnthropicTimeoutError as exc:
            raise TimeoutError(str(exc)) from exc
        except APIError as exc:
            raise LLMError(str(exc)) from exc
        
        # Extract the response content
        # Anthropic returns content as a list of blocks; we take the first text block
        content = ""
        if response.content:
            for block in response.content:
                if hasattr(block, "text"):
                    content = block.text
                    break
        
        # Extract usage statistics
        usage_data = response.usage
        if usage_data is None:
            usage = Usage(prompt_tokens=0, completion_tokens=0, total_tokens=0)
        else:
            usage = Usage(
                prompt_tokens=usage_data.input_tokens or 0,
                completion_tokens=usage_data.output_tokens or 0,
                total_tokens=(usage_data.input_tokens or 0) + (usage_data.output_tokens or 0),
            )
        
        return LLMResponse(
        content=content,
        model=response.model,
        usage=usage,
        provider="anthropic",
        )