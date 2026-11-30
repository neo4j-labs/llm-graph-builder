"""Live smoke test of the graphrag engine against real LLM providers (spends a few API tokens).

Not run by default. Run with your backend/.env keys:
  .venv/bin/pytest -m llm -s
Models: GRAPHRAG_LIVE_MODELS (comma-separated frontend keys), default openai_gpt_6_luna.
Checks that each provider accepts the request (incl. structured output for OpenAI/Anthropic)
and that names, descriptions and relationships come back in the shape the writer expects.
"""
import os
from pathlib import Path

import pytest
from dotenv import dotenv_values
from langchain_core.documents import Document

pytestmark = pytest.mark.llm

TEXT = (Path(__file__).parent / "golden" / "docs" / "acme_company.txt").read_text()[:900]


def _models():
    return [m.strip() for m in os.getenv("GRAPHRAG_LIVE_MODELS", "openai_gpt_6_luna").split(",") if m.strip()]


@pytest.fixture(autouse=True)
def _real_llm_env(monkeypatch):
    env_file = Path(__file__).resolve().parents[1] / ".env"
    for key, value in dotenv_values(env_file).items():
        if value and (key.startswith("LLM_MODEL_CONFIG_") or key.startswith("GOOGLE_")):
            monkeypatch.setenv(key, value)
    from src.extraction import llm_factory

    llm_factory.get_graphrag_llm.cache_clear()


@pytest.mark.parametrize("model", _models())
async def test_live_extraction(model):
    from src.extraction.extractor import extract_graph
    from src.extraction.llm_factory import get_graphrag_llm

    cfg = get_graphrag_llm(model)
    chunks = [{"chunk_id": "live-1", "chunk_doc": Document(page_content=TEXT)}]
    result = await extract_graph(model, chunks)
    entities = [e for cg in result.chunk_graphs for e in cg.entities]
    relations = [r for cg in result.chunk_graphs for r in cg.relations]
    described = sum(1 for e in entities if e.properties.get("description"))
    print(f"\n{model} ({cfg.provider}, structured={cfg.structured_output}): {len(entities)} entities, "
          f"{len(relations)} relationships, {described} with description, {result.token_usage} tokens")
    for e in entities[:8]:
        print(f"  {e.label:15s} {e.id}")
    assert result.failed_chunks == []
    assert len(entities) >= 3
    assert relations, "expected at least one relationship"
    assert any(e.id.startswith("Acme") for e in entities)
    assert all(not e.id.isdigit() for e in entities), "local LLM refs leaked into entity ids"
    assert result.token_usage > 0
