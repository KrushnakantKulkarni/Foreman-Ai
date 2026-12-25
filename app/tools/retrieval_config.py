"""Validated bounded configuration for vector and hybrid retrieval."""

import math
from dataclasses import dataclass
from typing import Self


@dataclass(frozen=True)
class RetrievalConfig:
    """Retrieval limit, cosine relevance floor, and hybrid ranking weights."""

    top_k: int = 5
    threshold: float = 0.30
    vector_weight: float = 0.7
    keyword_weight: float = 0.3

    def __post_init__(self) -> None:
        if type(self.top_k) is not int or not 1 <= self.top_k <= 10:
            raise ValueError("top_k must be an integer between 1 and 10")
        for name in ("threshold", "vector_weight", "keyword_weight"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError(f"{name} must be finite and between 0 and 1")
        if abs(self.vector_weight + self.keyword_weight - 1.0) > 1e-6:
            raise ValueError("vector_weight + keyword_weight must equal 1.0")

    @classmethod
    def for_strict_retrieval(cls) -> Self:
        """Return up to three high-confidence results."""
        return cls(top_k=3, threshold=0.50, vector_weight=0.8, keyword_weight=0.2)

    @classmethod
    def for_broad_exploration(cls) -> Self:
        """Return up to ten results with a broader cosine floor."""
        return cls(top_k=10, threshold=0.15, vector_weight=0.6, keyword_weight=0.4)

    @classmethod
    def for_balanced_retrieval(cls) -> Self:
        """Return up to five balanced results using cosine similarity >= 0.30."""
        return cls(top_k=5, threshold=0.30, vector_weight=0.7, keyword_weight=0.3)
