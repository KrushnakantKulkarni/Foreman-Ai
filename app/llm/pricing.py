"""
Static pricing table and cost calculation logic for LLM metering.

This module provides a pure function to estimate the USD cost of an LLM call
based on the provider, model, and token counts.
"""

# Pricing per 1,000 tokens (USD)
# Format: (provider, model): (input_cost_per_1k, output_cost_per_1k)
PRICING_TABLE: dict[tuple[str, str], tuple[float, float]] = {
    # OpenAI
    ("openai", "gpt-4"): (0.03, 0.06),
    ("openai", "gpt-4-turbo"): (0.01, 0.03),
    ("openai", "gpt-3.5-turbo"): (0.0005, 0.0015),
    ("openai", "text-embedding-3-small"): (0.00002, 0.0),
    # Anthropic
    ("anthropic", "claude-3-opus"): (0.015, 0.075),
    ("anthropic", "claude-3-sonnet"): (0.003, 0.015),
    ("anthropic", "claude-3-haiku"): (0.00025, 0.00125),
    ("anthropic", "claude-haiku-5-5"): (0.0001, 0.0005),
}

# Fallback rate for unknown models (conservative estimate)
FALLBACK_INPUT_COST_PER_1K = 0.01
FALLBACK_OUTPUT_COST_PER_1K = 0.02


def calculate_cost(
    provider: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
) -> float:
    """
    Calculate the estimated USD cost of an LLM call.
    
    Args:
        provider: The LLM provider (e.g., "openai", "anthropic")
        model: The model name (e.g., "gpt-4", "claude-3-sonnet")
        input_tokens: Number of prompt/input tokens
        output_tokens: Number of completion/output tokens
        
    Returns:
        Estimated cost in USD, rounded to 6 decimal places
    """
    # Normalize inputs for case-insensitive lookup
    provider_lower = provider.lower()
    model_lower = model.lower()
    
    # Look up pricing, fallback to default if unknown
    input_rate, output_rate = PRICING_TABLE.get(
        (provider_lower, model_lower),
        (FALLBACK_INPUT_COST_PER_1K, FALLBACK_OUTPUT_COST_PER_1K),
    )
    
    # Haiku 5.5 applies higher rates to prompts over 100K tokens.
    if (
        provider_lower == "anthropic"
        and model_lower == "claude-haiku-5-5"
        and input_tokens > 100_000
    ):
        input_rate, output_rate = 0.0005, 0.0025

    # Calculate cost: (tokens / 1000) * rate_per_1k
    input_cost = (input_tokens / 1000.0) * input_rate
    output_cost = (output_tokens / 1000.0) * output_rate
    
    # Small embedding requests can round to zero at the usage table's precision.
    return round(input_cost + output_cost, 6)
