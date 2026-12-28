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

from app.core.budget import dispatch_chat
from app.llm.models import (
    LLMRequest,
    LLMResponse,
    ToolCall,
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

    def __init__(
        self,
        api_key: str,
        base_url: str | None = None,
        *,
        allowed_tools: frozenset[str] = frozenset(),
    ) -> None:
        """
        Initialize the Anthropic adapter.
        
        Args:
            api_key: Anthropic API key
            base_url: Optional custom base URL (e.g., for proxies)
        """
        kwargs: dict = {"api_key": api_key, "max_retries": 0}
        if base_url is not None:
            kwargs["base_url"] = base_url
        
        self._client = AsyncAnthropic(**kwargs)
        self._allowed_tools = allowed_tools

    async def aclose(self) -> None:
        await self._client.close()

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
        }
        
        advertised = []
        if "send_email" in self._allowed_tools:
            advertised.append(
                {
                    "name": "send_email",
                    "description": (
                        "Propose an email for human approval. "
                        "Delivery is simulated and requires approval."
                    ),
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "to": {"type": "string"},
                            "subject": {"type": "string"},
                            "body": {"type": "string"},
                        },
                        "required": ["to", "subject", "body"],
                        "additionalProperties": False,
                    },
                }
            )
        if "search_knowledge_base" in self._allowed_tools:
            advertised.append({
                "name": "search_knowledge_base",
                "description": "Search the user's authorized knowledge base.",
                "input_schema": {
                    "type": "object",
                    "properties": {"query": {
                        "type": "string", "minLength": 1, "maxLength": 1000,
                    }},
                    "required": ["query"],
                    "additionalProperties": False,
                },
            })
        if advertised:
            params["tools"] = advertised

        # Add system message if present
        if system_message is not None:
            params["system"] = system_message
        
        try:
            response = await dispatch_chat(self._client.messages, "anthropic", params)
        except AnthropicRateLimitError:
            raise RateLimitError("provider_rate_limited") from None
        except AnthropicAuthError:
            raise AuthenticationError("provider_authentication_failed") from None
        except AnthropicTimeoutError:
            raise TimeoutError("provider_timeout") from None
        except APIError:
            raise LLMError("provider_unavailable") from None
        
        # Extract the response content
        # Anthropic returns content as a list of blocks; we take the first text block
        text_blocks = []
        tool_calls = []
        seen_ids = set()

        for block in response.content or []:
            if getattr(block, "type", None) == "tool_use":
                if block.name not in {"send_email", "search_knowledge_base"} or block.name not in self._allowed_tools:
                    raise LLMError("Unexpected tool proposal")

                call_id = getattr(block, "id", None)

                if (
                    not isinstance(call_id, str)
                    or not call_id.strip()
                    or call_id in seen_ids
                ):
                    raise LLMError("Invalid tool call ID")

                seen_ids.add(call_id)

                arguments = block.input

                valid_email = (
                    block.name != "send_email" or (
                        isinstance(arguments, dict)
                        and set(arguments) == {"to", "subject", "body"}
                        and all(isinstance(value, str) and value.strip() for value in arguments.values())
                    )
                )
                valid_rag = (
                    block.name != "search_knowledge_base" or (
                        isinstance(arguments, dict) and set(arguments) == {"query"}
                        and isinstance(arguments["query"], str)
                        and bool(arguments["query"].strip()) and len(arguments["query"]) <= 1000
                    )
                )
                if not valid_email or not valid_rag:
                    raise LLMError("Invalid tool arguments")

                tool_calls.append(
                    ToolCall(
                        id=block.id,
                        name=block.name,
                        arguments=arguments,
                    )
                )
            elif isinstance(getattr(block, "text", None), str):
                text_blocks.append(block.text)

        rag_count = sum(call.name == "search_knowledge_base" for call in tool_calls)
        if rag_count > 1 or (rag_count and any(call.name != "search_knowledge_base" for call in tool_calls)):
            raise LLMError("Invalid knowledge-base proposal batch")

        content = "\n".join(text_blocks)
        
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
        tool_calls=tool_calls,
        )
