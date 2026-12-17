"""
Abstract gateway interface for LLM providers.

This module defines the Protocol (structural subtyping) that all LLM adapters
must implement. Using Protocol instead of ABC allows adapters to be swappable
without forcing explicit inheritance — any class that implements the required
methods satisfies the contract (duck typing).
"""

from typing import Protocol

from app.llm.models import LLMRequest, LLMResponse
from typing import Protocol, runtime_checkable

@runtime_checkable
class LLMGateway(Protocol):
    """
    Provider-agnostic interface for LLM chat completions.
    
    Any class that implements the `chat` method with this signature
    satisfies the Protocol, regardless of whether it explicitly inherits
    from this class. This enables true vendor-agnostic design:
    
    - OpenAIAdapter implements this Protocol
    - AnthropicAdapter implements this Protocol
    - MockAdapter implements this Protocol (for testing)
    
    Calling code depends only on LLMGateway, never on specific providers.
    """

    async def chat(self, request: LLMRequest) -> LLMResponse:
        """
        Send a chat completion request to the LLM provider.
        
        Args:
            request: The LLMRequest containing messages, model, temperature, max_tokens
            
        Returns:
            LLMResponse with content, model, and usage statistics
            
        Raises:
            RateLimitError: When the provider's rate limit is exceeded
            AuthenticationError: When API key is invalid or missing
            TimeoutError: When the request times out
            LLMError: For any other provider-specific errors
        """
        ...