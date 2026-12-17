"""
Eval set for measuring retrieval quality.

This module defines 10 query-document pairs with known correct answers.
The hit-rate test uses this eval set to measure how often the correct
document appears in the top-k results.

Each pair covers a different retrieval scenario:
1. Exact keyword match
2. Semantic similarity (different words, similar meaning)
3. Technical term matching
4. Ambiguous query (multiple possible matches)
5. Multi-word compound concept
6. Synonym matching
7. Acronym expansion
8. Natural language question
9. Specific entity mention
10. Short query (edge case)

The eval set is deterministic and documented with rationale for each pair.
"""

from dataclasses import dataclass


@dataclass
class EvalDocument:
    """
    A document in the eval set.
    
    Attributes:
        filename: Unique filename for the document
        content: The document content (will be chunked and embedded)
    """
    filename: str
    content: str


@dataclass
class EvalQuery:
    """
    A query in the eval set with its expected answer.
    
    Attributes:
        query: The search query (natural language)
        expected_filename: The filename of the document that should be returned
        rationale: Why this test case is important for measuring retrieval quality
    """
    query: str
    expected_filename: str
    rationale: str


# ─────────────────────────────────────────────────────────────
# Eval Documents (10 documents with diverse content)
# ─────────────────────────────────────────────────────────────

EVAL_DOCUMENTS: list[EvalDocument] = [
    EvalDocument(
        filename="python_tutorial.txt",
        content="Python programming language tutorial for beginners. Learn Python syntax, data structures, and object-oriented programming. Python is a versatile programming language used in web development, data science, and automation.",
    ),
    EvalDocument(
        filename="italian_cooking.txt",
        content="Italian cooking recipes for pasta dishes. Learn how to cook pasta perfectly al dente. Traditional Italian cuisine includes spaghetti, fettuccine, and ravioli with various sauces.",
    ),
    EvalDocument(
        filename="machine_learning.txt",
        content="Introduction to machine learning algorithms and neural networks. Machine learning is a subset of artificial intelligence that enables systems to learn from data. Common algorithms include decision trees, support vector machines, and deep learning.",
    ),
    EvalDocument(
        filename="apple_tech.txt",
        content="Apple Inc. released new iPhone with advanced features. Apple is a technology company known for Mac computers, iPhones, and iPads. The company focuses on user experience and innovative design.",
    ),
    EvalDocument(
        filename="quantum_computing.txt",
        content="Quantum computing has many practical applications in cryptography and optimization. Quantum computers use qubits instead of classical bits. They can solve certain problems exponentially faster than classical computers.",
    ),
    EvalDocument(
        filename="car_manufacturing.txt",
        content="Car manufacturing processes and assembly lines. Automobile production involves stamping, welding, painting, and assembly. Modern car factories use robotics and automation to improve efficiency.",
    ),
    EvalDocument(
        filename="ai_safety.txt",
        content="Artificial intelligence safety and alignment research. AI safety focuses on ensuring that artificial intelligence systems behave as intended. Key concerns include value alignment, robustness, and interpretability.",
    ),
    EvalDocument(
        filename="learning_programming.txt",
        content="Best practices for learning programming: start with Python, practice daily, build projects, and join coding communities. Learning to code requires patience and consistent effort.",
    ),
    EvalDocument(
        filename="docker_deployment.txt",
        content="Docker containerization simplifies deployment and scaling. Docker containers package applications with their dependencies. Container orchestration with Kubernetes enables automated deployment and management.",
    ),
    EvalDocument(
        filename="api_design.txt",
        content="REST API design patterns and best practices. A well-designed API uses HTTP methods correctly, returns appropriate status codes, and provides clear documentation. API versioning helps maintain backward compatibility.",
    ),
]


# ─────────────────────────────────────────────────────────────
# Eval Queries (10 queries with expected answers)
# ─────────────────────────────────────────────────────────────

EVAL_QUERIES: list[EvalQuery] = [
    EvalQuery(
        query="Python programming",
        expected_filename="python_tutorial.txt",
        rationale="Exact keyword match: query contains exact terms from the document. Tests basic retrieval functionality.",
    ),
    EvalQuery(
        query="How to cook pasta",
        expected_filename="italian_cooking.txt",
        rationale="Semantic similarity: query uses different words ('cook pasta') but document contains related terms ('cooking recipes for pasta'). Tests semantic understanding.",
    ),
    EvalQuery(
        query="machine learning algorithms",
        expected_filename="machine_learning.txt",
        rationale="Technical term matching: query contains specific technical terms that appear in the document. Tests domain-specific retrieval.",
    ),
    EvalQuery(
        query="Apple new iPhone",
        expected_filename="apple_tech.txt",
        rationale="Ambiguous query: 'Apple' could refer to the fruit or the company. Query includes 'iPhone' to disambiguate. Tests entity resolution.",
    ),
    EvalQuery(
        query="quantum computing applications",
        expected_filename="quantum_computing.txt",
        rationale="Multi-word compound concept: query combines multiple technical terms. Tests retrieval of complex concepts.",
    ),
    EvalQuery(
        query="automobile manufacturing",
        expected_filename="car_manufacturing.txt",
        rationale="Synonym matching: query uses 'automobile' but document uses 'car'. Tests synonym understanding.",
    ),
    EvalQuery(
        query="AI safety alignment",
        expected_filename="ai_safety.txt",
        rationale="Acronym expansion: query uses 'AI' but document uses 'artificial intelligence'. Tests acronym handling.",
    ),
    EvalQuery(
        query="best way to learn programming",
        expected_filename="learning_programming.txt",
        rationale="Natural language question: query is phrased as a question. Tests retrieval of instructional content.",
    ),
    EvalQuery(
        query="Docker containerization",
        expected_filename="docker_deployment.txt",
        rationale="Specific entity mention: query contains specific technology name. Tests entity-specific retrieval.",
    ),
    EvalQuery(
        query="API design patterns",
        expected_filename="api_design.txt",
        rationale="Short query (edge case): query is concise but specific. Tests retrieval with minimal context.",
    ),
]


# ─────────────────────────────────────────────────────────────
# Helper Functions
# ─────────────────────────────────────────────────────────────

def get_document_by_filename(filename: str) -> EvalDocument | None:
    """
    Look up an eval document by filename.
    
    Args:
        filename: The filename to look up
        
    Returns:
        The EvalDocument if found, None otherwise
    """
    for doc in EVAL_DOCUMENTS:
        if doc.filename == filename:
            return doc
    return None


def get_all_eval_filenames() -> list[str]:
    """
    Get all filenames in the eval set.
    
    Returns:
        List of all document filenames
    """
    return [doc.filename for doc in EVAL_DOCUMENTS]


def validate_eval_set() -> None:
    """
    Validate the eval set for consistency.
    
    Raises:
        ValueError: If the eval set is invalid
    """
    # Check that we have exactly 10 documents
    if len(EVAL_DOCUMENTS) != 10:
        raise ValueError(f"Expected 10 documents, got {len(EVAL_DOCUMENTS)}")
    
    # Check that we have exactly 10 queries
    if len(EVAL_QUERIES) != 10:
        raise ValueError(f"Expected 10 queries, got {len(EVAL_QUERIES)}")
    
    # Check that all expected_filenames exist in EVAL_DOCUMENTS
    all_filenames = get_all_eval_filenames()
    for query in EVAL_QUERIES:
        if query.expected_filename not in all_filenames:
            raise ValueError(
                f"Query '{query.query}' references non-existent document '{query.expected_filename}'"
            )
    
    # Check that all filenames are unique
    if len(all_filenames) != len(set(all_filenames)):
        raise ValueError("Duplicate filenames found in EVAL_DOCUMENTS")
    
    print("Eval set validation passed!")