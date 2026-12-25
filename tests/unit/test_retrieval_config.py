import math

import pytest

from app.tools.retrieval_config import RetrievalConfig


@pytest.mark.parametrize("value", [True, False, 0, 11, 1.0, "5"])
def test_rejects_invalid_top_k(value):
    with pytest.raises(ValueError):
        RetrievalConfig(top_k=value)


@pytest.mark.parametrize("field", ["threshold", "vector_weight", "keyword_weight"])
@pytest.mark.parametrize("value", [-0.01, 1.01, math.nan, math.inf, -math.inf])
def test_rejects_invalid_float_values(field, value):
    with pytest.raises(ValueError):
        RetrievalConfig(**{field: value})


def test_presets_keep_approved_counts_weights_and_thresholds():
    assert (RetrievalConfig.for_strict_retrieval().top_k,
            RetrievalConfig.for_strict_retrieval().threshold) == (3, 0.50)
    assert (RetrievalConfig.for_balanced_retrieval().top_k,
            RetrievalConfig.for_balanced_retrieval().threshold) == (5, 0.30)
    broad = RetrievalConfig.for_broad_exploration()
    assert (broad.top_k, broad.threshold, broad.vector_weight, broad.keyword_weight) == (10, 0.15, 0.6, 0.4)


def test_zero_weight_presets_are_valid():
    assert RetrievalConfig(vector_weight=1.0, keyword_weight=0.0).vector_weight == 1.0
    assert RetrievalConfig(vector_weight=0.0, keyword_weight=1.0).keyword_weight == 1.0
