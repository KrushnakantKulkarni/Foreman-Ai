import pytest
from pydantic import ValidationError

from app.core.budget import BudgetError, chat_counts, microusd, price_snapshot
from app.core.config import Settings


def test_precise_admission_prices():
    price = price_snapshot("openai", "text-embedding-3-small")
    assert [microusd(price, count, 0) for count in (0, 1, 50, 51, 1000)] == [0, 1, 1, 2, 20]
    tier = price_snapshot("anthropic", "claude-haiku-5-5")
    assert microusd(tier, 10, 2, estimate=True) == 10
    assert microusd(tier, 10, 2) == 2
    assert microusd(tier, 100001, 0) == 50001
    for provider, model in [("openai", "test-model"), ("openai", "gpt-4-0613"),
                            ("anthropic", "claude-3-haiku-20240307")]:
        with pytest.raises(BudgetError, match="budget_pricing_unavailable"):
            price_snapshot(provider, model)


@pytest.mark.parametrize("provider,model,payload,expected", [
    # Valid positive input, including zero output and documented standard tier metadata.
    ("anthropic", "claude-3-haiku", {"model": "claude-3-haiku", "usage": {
        "input_tokens": 12, "output_tokens": 0}}, (12, 0)),
    ("anthropic", "claude-3-haiku", {"model": "claude-3-haiku", "usage": {
        "input_tokens": 12, "output_tokens": 4, "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0, "service_tier": "standard"}}, (12, 4)),
    ("openai", "gpt-4", {"model": "gpt-4", "usage": {
        "prompt_tokens": 12, "completion_tokens": 0, "total_tokens": 12}}, (12, 0)),
    ("openai", "gpt-4", {"model": "gpt-4", "service_tier": "default", "usage": {
        "prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16}}, (12, 4)),
    # Zero input must be rejected as refund evidence.
    ("anthropic", "claude-3-haiku", {"model": "claude-3-haiku", "usage": {
        "input_tokens": 0, "output_tokens": 0}}, None),
    ("anthropic", "claude-3-haiku", {"model": "claude-3-haiku", "usage": {
        "input_tokens": 0, "output_tokens": 5}}, None),
    ("openai", "gpt-4", {"model": "gpt-4", "usage": {
        "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}, None),
    ("openai", "gpt-4", {"model": "gpt-4", "usage": {
        "prompt_tokens": 0, "completion_tokens": 5, "total_tokens": 5}}, None),
    # Malformed, boolean, inconsistent, wrong-model, unsupported tiers and extra categories.
    ("anthropic", "claude-3-haiku", {"model": "claude-3-haiku", "usage": {
        "input_tokens": True, "output_tokens": 1}}, None),
    ("anthropic", "claude-3-haiku", {"model": "claude-3-haiku", "usage": {
        "input_tokens": 5, "output_tokens": False}}, None),
    ("anthropic", "claude-3-haiku", {"model": "claude-3-haiku", "usage": {
        "input_tokens": 5, "output_tokens": 1, "cache_read_input_tokens": 1}}, None),
    ("anthropic", "claude-3-haiku", {"model": "claude-3-haiku", "usage": {
        "input_tokens": 5, "output_tokens": 1, "cache_creation_input_tokens": 1}}, None),
    ("anthropic", "claude-3-haiku", {"model": "claude-3-haiku", "usage": {
        "input_tokens": 5, "output_tokens": 1,
        "cache_creation": {"ephemeral_5m_input_tokens": 0}}}, None),
    ("anthropic", "claude-3-haiku", {"model": "claude-3-haiku", "usage": {
        "input_tokens": 5, "output_tokens": 1, "service_tier": "batch"}}, None),
    ("anthropic", "claude-3-haiku", {"model": "claude-3-haiku", "service_tier": "default",
        "usage": {"input_tokens": 5, "output_tokens": 1}}, None),
    ("anthropic", "claude-3-haiku", {"model": "claude-3-haiku-20240307",
        "usage": {"input_tokens": 5, "output_tokens": 1}}, None),
    ("openai", "gpt-4", {"model": "gpt-4", "usage": {
        "prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 5}}, None),
    ("openai", "gpt-4", {"model": "gpt-4", "usage": {
        "prompt_tokens": 5, "completion_tokens": 1}}, None),
    ("openai", "gpt-4", {"model": "gpt-4", "service_tier": "flex", "usage": {
        "prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}}, None),
    ("openai", "gpt-4", {"model": "gpt-4", "usage": {
        "prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6,
        "prompt_tokens_details": {"cached_tokens": 0}}}, None),
    ("openai", "gpt-4", {"model": "gpt-4", "usage": {
        "prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6,
        "completion_tokens_details": {"reasoning_tokens": 0}}}, None),
    ("openai", "gpt-4", {"model": "gpt-4-0613", "usage": {
        "prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}}, None),
    ("other", "gpt-4", {"model": "gpt-4", "usage": {
        "prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}}, None),
])
def test_chat_counts_validation(provider, model, payload, expected):
    assert chat_counts(provider, model, payload) == expected


def test_anthropic_counts_include_thinking_once():
    model = "claude-haiku-5-5"
    assert chat_counts("anthropic", model, {"model": model, "usage": {
        "input_tokens": 18, "output_tokens": 4, "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0, "service_tier": "standard", "inference_geo": "global",
        "speed": "standard", "cache_creation": {
            "ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0,
        }, "output_tokens_details": {"thinking_tokens": 4},
    }}) == (18, 4)


@pytest.mark.parametrize("overrides", [
    {"speed": "fast"},
    {"speed": None},
    {"inference_geo": "us"},
    {"inference_geo": False},
    {"iterations": []},
    {"server_tool_use": {"web_search_requests": 1}},
    {"cache_creation_input_tokens": False},
    {"cache_read_input_tokens": 1},
    {"cache_creation_input_tokens": 1, "cache_creation": {
        "ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0}},
    {"cache_creation": {"ephemeral_5m_input_tokens": 1, "ephemeral_1h_input_tokens": 0}},
    {"cache_creation": {"ephemeral_5m_input_tokens": False, "ephemeral_1h_input_tokens": 0}},
    {"cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0, "extra": 0}},
    {"cache_creation": None},
    {"output_tokens_details": []},
    {"output_tokens_details": {"thinking_tokens": 0, "extra": 0}},
    {"output_tokens_details": {"thinking_tokens": False}},
    {"output_tokens_details": {"thinking_tokens": -1}},
    {"output_tokens_details": {"thinking_tokens": 5}},
    {"output_tokens_details": {"thinking_tokens": 0}, "output_tokens": "4"},
])
def test_anthropic_rejects_unsupported_or_malformed_usage(overrides):
    usage = {"input_tokens": 18, "output_tokens": 4, "cache_creation_input_tokens": 0, **overrides}
    model = "claude-haiku-5-5"
    assert chat_counts("anthropic", model, {"model": model, "usage": usage}) is None


def test_anthropic_requires_aggregate_for_cache_breakdown():
    model = "claude-haiku-5-5"
    usage = {"input_tokens": 18, "output_tokens": 4, "cache_creation": {
        "ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0,
    }}
    assert chat_counts("anthropic", model, {"model": model, "usage": usage}) is None


@pytest.mark.parametrize("value", [-1, "0.0001", "Infinity", "NaN", True, 2**63, "", "1e6"])
def test_invalid_settings(value):
    with pytest.raises(ValidationError):
        Settings(owner_daily_budget_microusd=value)


def test_budget_defaults():
    values = Settings(_env_file=None, SECRET_KEY="test")
    assert (values.demo_daily_budget_microusd, values.owner_daily_budget_microusd,
            values.platform_daily_budget_microusd) == (100000, 1000000, 2000000)
