"""Entity/relation extraction on neo4j-graphrag.

Selected with EXTRACTION_ENGINE=graphrag (default: langchain, the LLMGraphTransformer path).
Diffbot is not an LLM and always uses the langchain engine.
"""
import os

GRAPHRAG = "graphrag"
LANGCHAIN = "langchain"


def extraction_engine(model: str | None) -> str:
    """The engine to use for this model, from EXTRACTION_ENGINE (graphrag | langchain)."""
    engine = (os.getenv("EXTRACTION_ENGINE") or LANGCHAIN).strip().lower()
    if engine not in (GRAPHRAG, LANGCHAIN):
        raise ValueError(f"EXTRACTION_ENGINE must be '{GRAPHRAG}' or '{LANGCHAIN}', got '{engine}'")
    if model and "diffbot" in model.lower():
        return LANGCHAIN
    return engine
