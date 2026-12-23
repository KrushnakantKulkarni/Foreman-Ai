import pytest

from app.llm.pricing import calculate_cost


@pytest.mark.parametrize(
    "input_tokens, output_tokens, expected",
    [
        (1000, 1000, 0.0006),
        (100000, 1000, 0.0105),
        (100001, 1000, 0.052501),
        (200000, 1000, 0.1025),
        (10, 5, 0.000004),
        (0, 0, 0.0),
    ],
)
def test_haiku_55_pricing(
    input_tokens, output_tokens, expected
):
    assert calculate_cost(
        provider="anthropic",
        model="claude-haiku-5-5",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    ) == pytest.approx(expected)
