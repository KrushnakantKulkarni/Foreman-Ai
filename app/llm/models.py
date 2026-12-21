"""
Shared Pydantic models for LLM gateway.

These models define the universal contract that all LLM adapters must follow,
ensuring provider-agnostic communication.
"""

from pydantic import BaseModel, Field
from typing import Literal


class Message(BaseModel):
    """A single message in a conversation."""
    role: Literal["system", "user", "assistant"]
    content: str


class Usage(BaseModel):
    """Token usage statistics from an LLM response."""
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


class LLMRequest(BaseModel):
    """Request to an LLM provider."""
    messages: list[Message]
    model: str
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    max_tokens: int = Field(default=1000, gt=0)


class ToolCall(BaseModel):
    """An untrusted tool proposal returned by an LLM."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments: dict


class LLMResponse(BaseModel):
    """Response from an LLM provider."""
    content: str
    model: str
    usage: Usage
    provider: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)


class LLMError(Exception):
    """Base exception for LLM gateway errors."""
    pass


class RateLimitError(LLMError):
    """Raised when the LLM provider rate limit is exceeded."""
    pass


class AuthenticationError(LLMError):
    """Raised when authentication with the LLM provider fails."""
    pass


class TimeoutError(LLMError):
    """Raised when the LLM provider request times out."""
    pass
