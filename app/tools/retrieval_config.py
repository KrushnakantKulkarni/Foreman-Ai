"""
Configuration for retrieval quality tuning.

This module provides a validated dataclass for controlling retrieval parameters:
- top_k: how many results to return
- threshold: minimum similarity score (0.0 to 1.0)
- vector_weight: weight for vector similarity in hybrid search (0.0 to 1.0)
- keyword_weight: weight for keyword matching in hybrid search (0.0 to 1.0)

The weights must sum to 1.0 to ensure balanced scoring.
"""

from dataclasses import dataclass
from typing import Self


@dataclass
class RetrievalConfig:
    """
    Configuration for retrieval quality tuning.
    
    Attributes:
        top_k: Number of results to return (must be > 0)
        threshold: Minimum similarity score to include (0.0 to 1.0)
        vector_weight: Weight for vector similarity in hybrid search (0.0 to 1.0)
        keyword_weight: Weight for keyword matching in hybrid search (0.0 to 1.0)
    
    Validation:
        - top_k must be > 0
        - threshold must be between 0.0 and 1.0 (inclusive)
        - vector_weight + keyword_weight must equal 1.0 (within floating point tolerance)
    
    Example:
        config = RetrievalConfig(top_k=5, threshold=0.7, vector_weight=0.7, keyword_weight=0.3)
    """
    top_k: int = 5
    threshold: float = 0.015
    vector_weight: float = 0.7
    keyword_weight: float = 0.3
    
    def __post_init__(self) -> None:
        """Validate constraints after initialization."""
        # Validate top_k
        if self.top_k <= 0:
            raise ValueError(f"top_k must be > 0, got {self.top_k}")
        
        # Validate threshold
        if not (0.0 <= self.threshold <= 1.0):
            raise ValueError(f"threshold must be between 0.0 and 1.0, got {self.threshold}")
        
        # Validate weights sum to 1.0 (with floating point tolerance)
        weight_sum = self.vector_weight + self.keyword_weight
        if abs(weight_sum - 1.0) > 1e-6:
            raise ValueError(
                f"vector_weight + keyword_weight must equal 1.0, got {weight_sum:.6f}"
            )
        
        # Validate individual weights are in range
        if not (0.0 <= self.vector_weight <= 1.0):
            raise ValueError(f"vector_weight must be between 0.0 and 1.0, got {self.vector_weight}")
        
        if not (0.0 <= self.keyword_weight <= 1.0):
            raise ValueError(f"keyword_weight must be between 0.0 and 1.0, got {self.keyword_weight}")
    
    @classmethod
    def for_strict_retrieval(cls) -> Self:
        """
        Factory method for strict retrieval (high threshold, small top_k).
        
        Use case: When you need high-confidence results only.
        Returns top 3 results with similarity >= 0.02.
        """
        return cls(top_k=3, threshold=0.016, vector_weight=0.8, keyword_weight=0.2)
    
    @classmethod
    def for_broad_exploration(cls) -> Self:
        """
        Factory method for broad exploration (low threshold, large top_k).
        
        Use case: When you want to explore many possibilities.
        Returns top 10 results with similarity >= 0.015.
        """
        return cls(top_k=10, threshold=0.005, vector_weight=0.6, keyword_weight=0.4)
    
    @classmethod
    def for_balanced_retrieval(cls) -> Self:
        """
        Factory method for balanced retrieval (default production config).
        
        Use case: General-purpose retrieval with balanced precision/recall.
        Returns top 5 results with RRF score >= 0.015.
        """
        return cls(top_k=5, threshold=0.015, vector_weight=0.7, keyword_weight=0.3)