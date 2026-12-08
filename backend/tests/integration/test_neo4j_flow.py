"""End-to-end flow against a real Neo4j, with the LLM replaced by a fixed graph.

Runs once per extraction engine (langchain, graphrag): both must produce the same graph shape.

This is the graph-shape contract both extraction engines must keep:
  (:Document)<-[:PART_OF]-(:Chunk)-[:HAS_ENTITY]->(:__Entity__:<Label>)
  entity nodes carry `id` and `description`; FIRST_CHUNK / NEXT_CHUNK link chunks.

Run:  NEO4J_URI=neo4j://localhost:7687 NEO4J_USERNAME=neo4j NEO4J_PASSWORD=... pytest -m neo4j
The test does NOT wipe the database. It uses a unique file name and unique entity
names, and deletes what it created through the API at the end.
"""
import base64
import json
import os
import uuid

import pytest
from neo4j import GraphDatabase

from tests.conftest import TEST_MODEL

pytestmark = pytest.mark.neo4j

NEO4J_URI = os.getenv("NEO4J_URI")
NEO4J_USERNAME = os.getenv("NEO4J_USERNAME", "neo4j")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD")
NEO4J_DATABASE = os.getenv("NEO4J_DATABASE", "neo4j")


@pytest.fixture(scope="module")
def neo4j_creds():
    if not NEO4J_URI or not NEO4J_PASSWORD:
        pytest.skip("NEO4J_URI / NEO4J_PASSWORD not set")
    return {
        "uri": NEO4J_URI,
        "userName": NEO4J_USERNAME,
        "password": base64.b64encode(NEO4J_PASSWORD.encode()).decode(),
        "database": NEO4J_DATABASE,
    }


@pytest.fixture(scope="module")
def driver():
    if not NEO4J_URI or not NEO4J_PASSWORD:
        pytest.skip("NEO4J_URI / NEO4J_PASSWORD not set")
    drv = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD))
    yield drv
    drv.close()


def _fake_graph_from_llm(suffix):
    """Replacement for src.main.get_graph_from_llm returning one fixed graph per combined chunk."""
    from langchain_community.graphs.graph_document import GraphDocument, Node, Relationship
    from langchain_core.documents import Document

    from src.llm import get_combined_chunks

    async def fake(model, chunkId_chunkDoc_list, allowedNodes, allowedRelationship, chunks_to_combine,
                   additional_instructions=None):
        docs = []
        for combined in get_combined_chunks(chunkId_chunkDoc_list, chunks_to_combine):
            alice = Node(id=f"Alice {suffix}", type="Person", properties={"description": "An engineer"})
            acme = Node(id=f"Acme {suffix}", type="Company", properties={"description": "A company"})
            rel = Relationship(source=alice, target=acme, type="WORKS_AT")
            docs.append(GraphDocument(nodes=[alice, acme], relationships=[rel],
                                      source=Document(page_content=combined.page_content,
                                                      metadata=combined.metadata)))
        return docs, 123

    return fake


def _install_fake_graphrag_llm(monkeypatch, suffix):
    """graphrag engine: the real extractor + writer run; only the LLM call is faked."""
    from neo4j_graphrag.llm.types import LLMResponse, LLMUsage

    from src.extraction import extractor
    from src.extraction.llm_factory import GraphragLLM

    answer = json.dumps({
        "nodes": [{"id": "0", "label": "Person", "properties": {"name": f"alice {suffix}", "description": "An engineer"}},
                  {"id": "1", "label": "Company", "properties": {"name": f"Acme {suffix}", "description": "A company"}}],
        "relationships": [{"type": "works at", "start_node_id": "0", "end_node_id": "1", "properties": {}}],
    })

    class FakeLLM:
        supports_structured_output = False

        async def ainvoke(self, prompt, *args, **kwargs):
            return LLMResponse(content=answer, usage=LLMUsage(total_tokens=123))

    monkeypatch.setattr(extractor, "get_graphrag_llm", lambda model: GraphragLLM(FakeLLM(), "fake", "fake", False))


@pytest.mark.parametrize("engine", ["langchain", "graphrag"])
def test_upload_extract_query_delete(client, neo4j_creds, driver, monkeypatch, tmp_path, engine):
    import src.main as main_module

    # Digits only, so the graphrag engine's title-casing of entity names leaves the ids unchanged.
    suffix = str(uuid.uuid4().int)[:8]
    file_name = f"phase0_{engine}_{suffix}.txt"
    monkeypatch.setenv("EXTRACTION_ENGINE", engine)
    if engine == "langchain":
        monkeypatch.setattr(main_module, "get_graph_from_llm", _fake_graph_from_llm(suffix))
    else:
        _install_fake_graphrag_llm(monkeypatch, suffix)

    # 1. connect (the reply must carry real connection info, not just status "Success")
    body = client.post("/connect", data=neo4j_creds).json()
    assert body["status"] == "Success", body
    assert "Connection Failed" not in str(body["data"].get("message", "")), body
    assert "db_vector_dimension" in body["data"], body

    # 2. upload (single chunk)
    text = ("Alice is a software engineer. She works at Acme, a graph database company. " * 20).encode()
    data = {**neo4j_creds, "chunkNumber": "1", "totalChunks": "1", "originalname": file_name,
            "model": TEST_MODEL, "uploadId": f"up-{suffix}"}
    body = client.post("/upload", data=data, files={"file": (file_name, text, "text/plain")}).json()
    assert body["status"] == "Success", body

    try:
        # 3. extract
        data = {**neo4j_creds, "model": TEST_MODEL, "source_type": "local file", "file_name": file_name,
                "token_chunk_size": "100", "chunk_overlap": "10", "chunks_to_combine": "1",
                "embedding_provider": "sentence-transformer", "embedding_model": "all-MiniLM-L6-v2"}
        body = client.post("/extract", data=data).json()
        assert body["status"] == "Success", body
        assert body["data"]["status"] == "Completed"
        assert body["data"]["token_usage"] >= 123

        # 4. sources_list shows the document as Completed
        body = client.post("/sources_list", data=neo4j_creds).json()
        assert body["status"] == "Success", body
        doc = next(d for d in body["data"] if d["fileName"] == file_name)
        assert doc["status"] == "Completed"

        # 5. graph shape contract
        with driver.session(database=NEO4J_DATABASE) as session:
            rec = session.run(
                """
                MATCH (d:Document {fileName: $f})
                OPTIONAL MATCH (d)<-[:PART_OF]-(c:Chunk)
                WITH d, count(DISTINCT c) AS chunks
                OPTIONAL MATCH (d)-[:FIRST_CHUNK]->(fc:Chunk)
                WITH d, chunks, count(fc) AS first_chunks
                OPTIONAL MATCH (d)<-[:PART_OF]-(:Chunk)-[:HAS_ENTITY]->(e:__Entity__)
                RETURN chunks, first_chunks, count(DISTINCT e) AS entities,
                       collect(DISTINCT e.id) AS ids,
                       all(x IN collect(e) WHERE x.description IS NOT NULL) AS all_described
                """,
                f=file_name,
            ).single()
            assert rec["chunks"] >= 1
            assert rec["first_chunks"] == 1
            # Same names in every chunk must MERGE into exactly 2 entities.
            assert rec["entities"] == 2
            assert set(rec["ids"]) == {f"Alice {suffix}", f"Acme {suffix}"}
            assert rec["all_described"]
            rel = session.run(
                "MATCH (:Person {id: $a})-[r:WORKS_AT]->(:Company {id: $b}) RETURN count(r) AS n",
                a=f"Alice {suffix}", b=f"Acme {suffix}",
            ).single()
            assert rel["n"] == 1
            emb = session.run(
                "MATCH (c:Chunk)-[:PART_OF]->(:Document {fileName: $f}) "
                "RETURN all(x IN collect(c) WHERE x.embedding IS NOT NULL) AS ok", f=file_name,
            ).single()
            assert emb["ok"]

        # 6. graph_query returns nodes for the UI
        body = client.post("/graph_query", data={**neo4j_creds, "document_names": json.dumps([file_name])}).json()
        assert body["status"] == "Success", body
        assert len(body["data"]["nodes"]) > 0
        assert len(body["data"]["relationships"]) > 0
    finally:
        # 7. delete what we created
        body = client.post("/delete_document_and_entities", data={
            **neo4j_creds, "filenames": json.dumps([file_name]),
            "source_types": json.dumps(["local file"]), "deleteEntities": "true"}).json()
        assert body["status"] == "Success", body

    with driver.session(database=NEO4J_DATABASE) as session:
        left = session.run(
            "MATCH (n) WHERE n.fileName = $f OR n.id IN [$a, $b] RETURN count(n) AS n",
            f=file_name, a=f"Alice {suffix}", b=f"Acme {suffix}",
        ).single()
        assert left["n"] == 0
