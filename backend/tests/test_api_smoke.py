"""API smoke tests for the endpoints the frontend uses.

Every external dependency (Neo4j, LLM, loaders) is patched on the ``score`` module,
so these tests lock in routing, form parsing, credential decoding and the
``create_api_response`` envelope. They run on unmodified upstream code.
"""
import json

import pytest

from tests.conftest import TEST_MODEL, TEST_PASSWORD


def _assert_envelope(body, status="Success"):
    assert isinstance(body, dict)
    assert body["status"] == status, body


# --- health / auth ---------------------------------------------------------------

def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["healthy"] is True


def test_verify_auth_without_auth_required(client):
    resp = client.get("/verify_auth")
    assert resp.status_code == 200
    _assert_envelope(resp.json())
    assert resp.json()["data"]["email"] is None


# --- connect ---------------------------------------------------------------------

def test_connect_success_decodes_base64_password(client, creds, fake_graph, monkeypatch, score_module):
    seen = {}

    def fake_check(graph, database, email, uri):
        seen["password"] = graph.credentials.password
        seen["database"] = database
        return {"db_vector_dimension": 384, "application_dimension": 384, "message": "Connection Successful"}

    monkeypatch.setattr(score_module, "connection_check_and_get_vector_dimensions", fake_check)
    resp = client.post("/connect", data=creds)
    assert resp.status_code == 200
    body = resp.json()
    _assert_envelope(body)
    assert body["data"]["message"] == "Connection Successful"
    assert "elapsed_api_time" in body["data"]
    assert "gcs_file_cache" in body["data"]
    # Contract with frontend btoa(): backend must receive the decoded password.
    assert seen["password"] == TEST_PASSWORD
    assert seen["database"] == "neo4j"


def test_connect_failure_returns_failed_envelope(client, creds, monkeypatch, score_module):
    def boom(credentials):
        raise RuntimeError("Could not connect to bolt server")

    monkeypatch.setattr(score_module, "create_graph_database_connection", boom)
    resp = client.post("/connect", data=creds)
    assert resp.status_code == 200
    body = resp.json()
    _assert_envelope(body, "Failed")
    assert "Connection failed" in body["message"]
    assert "Could not connect" in body["error"]


# --- sources_list / schema ---------------------------------------------------------

def test_sources_list(client, creds, monkeypatch, score_module):
    docs = [{"fileName": "a.txt", "status": "Completed", "nodeCount": 3}]
    monkeypatch.setattr(score_module, "get_source_list_from_graph", lambda credentials: docs)
    resp = client.post("/sources_list", data=creds)
    body = resp.json()
    _assert_envelope(body)
    assert body["data"] == docs


def test_sources_list_failure_hides_internal_error(client, creds, monkeypatch, score_module):
    def boom(credentials):
        raise RuntimeError("secret stack detail")

    monkeypatch.setattr(score_module, "get_source_list_from_graph", boom)
    body = client.post("/sources_list", data=creds).json()
    _assert_envelope(body, "Failed")
    assert body["error"] == "Internal server error"
    assert "secret" not in json.dumps(body)


def test_schema(client, creds, monkeypatch, score_module):
    triplets = {"triplets": ["Person-WORKS_AT->Company"]}
    monkeypatch.setattr(score_module, "get_labels_and_relationtypes", lambda credentials: triplets)
    body = client.post("/schema", data=creds).json()
    _assert_envelope(body)
    assert body["data"] == triplets


# --- upload ---------------------------------------------------------------------

def test_upload_last_chunk_creates_source_node(client, creds, fake_graph, monkeypatch, score_module):
    calls = {}

    def fake_upload(graph, model, file, chunk_number, total_chunks, originalname, uri, chunk_dir, merged_dir, upload_id):
        calls.update(model=model, name=originalname, upload_id=upload_id, content=file.file.read())
        return {"file_size": 11, "file_name": originalname, "file_extension": "txt", "message": "Chunk 1/1 saved"}

    monkeypatch.setattr(score_module, "upload_file", fake_upload)
    data = {**creds, "chunkNumber": "1", "totalChunks": "1", "originalname": "hello.txt",
            "model": TEST_MODEL, "uploadId": "abc-123"}
    resp = client.post("/upload", data=data, files={"file": ("hello.txt", b"hello world", "text/plain")})
    body = resp.json()
    _assert_envelope(body)
    assert body["message"] == "Source Node Created Successfully"
    assert body["data"]["file_name"] == "hello.txt"
    assert calls == {"model": TEST_MODEL, "name": "hello.txt", "upload_id": "abc-123", "content": b"hello world"}


def test_upload_rejects_path_traversal_upload_id(client, creds, fake_graph, monkeypatch, score_module):
    class FakeDataAccess:
        def __init__(self, graph):
            pass

        def update_exception_db(self, *args, **kwargs):
            return None

    monkeypatch.setattr(score_module, "graphDBdataAccess", FakeDataAccess)
    monkeypatch.setattr(score_module, "upload_file", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not be called")))
    data = {**creds, "chunkNumber": "1", "totalChunks": "1", "originalname": "hello.txt",
            "model": TEST_MODEL, "uploadId": "../../etc"}
    body = client.post("/upload", data=data, files={"file": ("hello.txt", b"x", "text/plain")}).json()
    _assert_envelope(body, "Failed")


# --- url/scan -------------------------------------------------------------------

def test_url_scan_wikipedia(client, creds, fake_graph, monkeypatch, score_module):
    monkeypatch.setattr(score_module, "create_source_node_graph_url_wikipedia",
                        lambda graph, params: (["Neo4j"], 1, 0))
    data = {**creds, "model": TEST_MODEL, "source_type": "Wikipedia",
            "wiki_query": "https://en.wikipedia.org/wiki/Neo4j"}
    body = client.post("/url/scan", data=data).json()
    _assert_envelope(body)
    assert body["success_count"] == 1
    assert body["failed_count"] == 0
    assert body["file_name"] == ["Neo4j"]


def test_url_scan_unknown_source_type(client, creds, fake_graph):
    body = client.post("/url/scan", data={**creds, "model": TEST_MODEL, "source_type": "ftp"}).json()
    _assert_envelope(body, "Failed")


def test_url_scan_requires_model(client, creds):
    resp = client.post("/url/scan", data={**creds, "source_type": "Wikipedia"})
    assert resp.status_code == 422


# --- extract --------------------------------------------------------------------

class _CountingDataAccess:
    def __init__(self, graph):
        pass

    def update_node_relationship_count(self, file_name):
        return {file_name: {"chunkNodeCount": 2, "chunkRelCount": 3, "entityNodeCount": 4,
                            "entityEntityRelCount": 1, "communityNodeCount": 0, "communityRelCount": 0,
                            "nodeCount": 6, "relationshipCount": 4}}


_EXTRACT_FIELDS = {"token_chunk_size": "200", "chunk_overlap": "20", "chunks_to_combine": "1",
                   "embedding_provider": "sentence-transformer", "embedding_model": "all-MiniLM-L6-v2"}


@pytest.mark.parametrize("drop", ["token_chunk_size", "chunk_overlap", "chunks_to_combine",
                                  "embedding_provider", "embedding_model"])
def test_extract_requires_processing_fields(client, creds, fake_graph, monkeypatch, score_module, drop):
    monkeypatch.setattr(score_module, "is_configured_model", lambda model: True)
    data = {**creds, **_EXTRACT_FIELDS, "model": TEST_MODEL, "source_type": "local file", "file_name": "a.txt"}
    data.pop(drop)
    body = client.post("/extract", data=data).json()
    assert body["status"] == "Failed" and drop in body["error"]
    assert fake_graph == []  # refused before connecting to Neo4j


def test_extract_refuses_unknown_model(client, creds, fake_graph, monkeypatch):
    monkeypatch.delenv("LLM_MODEL_CONFIG_NOT_A_MODEL", raising=False)
    data = {**creds, **_EXTRACT_FIELDS, "model": "not_a_model", "source_type": "local file", "file_name": "a.txt"}
    body = client.post("/extract", data=data).json()
    assert body["status"] == "Failed" and body["error"] == "Unsupported model"
    assert fake_graph == []


def test_is_configured_model(monkeypatch):
    from src.extraction.llm_factory import is_configured_model
    monkeypatch.setenv("LLM_MODEL_CONFIG_OPENAI_GPT_X", "gpt-x,key")
    monkeypatch.setenv("LLM_MODEL_CONFIG_EMPTY_ONE", "")
    assert is_configured_model("openai_gpt_x") and is_configured_model("openai.gpt.x".replace(".", "_"))
    assert not any(is_configured_model(m) for m in ("empty_one", "q50309_oracle_probe", "", None, "  "))


def test_get_llm_error_does_not_name_the_setting(monkeypatch):
    from src.llm import get_llm
    from src.shared.llm_graph_builder_exception import LLMGraphBuilderException
    monkeypatch.delenv("LLM_MODEL_CONFIG_NOT_A_MODEL", raising=False)
    with pytest.raises(LLMGraphBuilderException, match="^Unsupported model$"):
        get_llm("not_a_model")


def test_extract_local_file_routes_and_merges_counts(client, creds, fake_graph, monkeypatch, score_module):
    seen = {}

    async def fake_extract(credentials, params, merged_file_path):
        seen.update(file=params.file_name, path=merged_file_path, model=params.model,
                    instructions=params.additional_instructions)
        return {"create_connection": "0.01"}, {"fileName": params.file_name, "status": "Completed",
                                                "nodeCount": 6, "relationshipCount": 4, "token_usage": 42}

    monkeypatch.setattr(score_module, "graphDBdataAccess", _CountingDataAccess)
    monkeypatch.setattr(score_module, "extract_graph_from_file_local_file", fake_extract)
    monkeypatch.setattr(score_module, "is_configured_model", lambda model: model == TEST_MODEL)
    data = {**creds, **_EXTRACT_FIELDS, "model": TEST_MODEL, "source_type": "local file", "file_name": "hello.txt",
            "additional_instructions": "Focus on people"}
    body = client.post("/extract", data=data).json()
    _assert_envelope(body)
    assert body["file_source"] == "local file"
    d = body["data"]
    assert d["status"] == "Completed"
    assert d["entityNodeCount"] == 4 and d["chunkNodeCount"] == 2
    assert d["create_connection"] == "0.01"  # uri_latency merged into data
    assert seen["file"] == "hello.txt"
    assert "/merged_files/" in seen["path"] and seen["path"].endswith("/hello.txt")
    assert seen["instructions"] == "Focus on people"


def test_extract_unknown_source_type(client, creds, fake_graph, monkeypatch, score_module):
    monkeypatch.setattr(score_module, "graphDBdataAccess", _CountingDataAccess)
    body = client.post("/extract", data={**creds, "model": TEST_MODEL, "source_type": "ftp"}).json()
    _assert_envelope(body, "Failed")


# --- chat ----------------------------------------------------------------------

def test_chat_bot_vector_mode(client, creds, fake_graph, monkeypatch, score_module):
    seen = {}

    def fake_qa_rag(graph, model, question, document_names, mode, email, uri, embedding_provider, embedding_model):
        seen.update(model=model, question=question, mode=mode, docs=document_names)
        return {"session_id": "s1", "message": "Neo4j is a graph database.",
                "info": {"sources": ["a.txt"], "model": model, "mode": mode}, "user": "chatbot"}

    monkeypatch.setattr(score_module, "QA_RAG", fake_qa_rag)
    data = {**creds, "model": TEST_MODEL, "question": "What is Neo4j?", "document_names": "[]",
            "session_id": "s1", "mode": "vector"}
    body = client.post("/chat_bot", data=data).json()
    _assert_envelope(body)
    assert body["data"]["message"] == "Neo4j is a graph database."
    assert "response_time" in body["data"]["info"]
    assert seen == {"model": TEST_MODEL, "question": "What is Neo4j?", "mode": "vector", "docs": "[]"}


def test_chat_bot_failure_returns_mode(client, creds, fake_graph, monkeypatch, score_module):
    def boom(**kwargs):
        raise RuntimeError("llm down")

    monkeypatch.setattr(score_module, "QA_RAG", boom)
    body = client.post("/chat_bot", data={**creds, "model": TEST_MODEL, "question": "q", "mode": "vector"}).json()
    _assert_envelope(body, "Failed")
    assert body["data"] == "vector"


# --- schema from text ----------------------------------------------------------

def test_populate_graph_schema(client, monkeypatch, score_module):
    schema = [{"label": "Person", "relationshipTypes": ["WORKS_AT"]}]
    monkeypatch.setattr(score_module, "populate_graph_schema_from_text", lambda text, model, desc, local: schema)
    data = {"input_text": "Alice works at Acme.", "model": TEST_MODEL,
            "is_schema_description_checked": "false", "is_local_storage": "false"}
    body = client.post("/populate_graph_schema", data=data).json()
    _assert_envelope(body)
    assert body["data"] == schema


# --- evaluation metrics (locks the response shape) ------------------------------

def test_metric_shape(client, monkeypatch, score_module):
    def fake_ragas(question, context, answer, model, embedding_provider, embedding_model):
        assert len(answer) == 2
        return {"faithfulness": [0.9, 0.5], "answer_relevancy": [0.8, 0.4], "context_entity_recall": [0.7, 0.3]}

    monkeypatch.setattr(score_module, "get_ragas_metrics", fake_ragas)
    data = {"question": "q", "context": json.dumps(["c1", "c2"]), "answer": json.dumps(["a1", "a2"]),
            "model": TEST_MODEL, "mode": json.dumps(["vector", "graph"])}
    body = client.post("/metric", data=data).json()
    _assert_envelope(body)
    assert body["data"] == {
        "vector": {"faithfulness": 0.9, "answer_relevancy": 0.8, "context_entity_recall": 0.7},
        "graph": {"faithfulness": 0.5, "answer_relevancy": 0.4, "context_entity_recall": 0.3},
    }


def test_metric_error_passthrough(client, monkeypatch, score_module):
    monkeypatch.setattr(score_module, "get_ragas_metrics", lambda *a: {"error": "Unsupported model for evaluation: diffbot"})
    data = {"question": "q", "context": "[]", "answer": "[]", "model": "diffbot", "mode": "[]"}
    body = client.post("/metric", data=data).json()
    _assert_envelope(body, "Failed")
    assert "Unsupported model" in body["error"]


def test_additional_metrics_shape(client, monkeypatch, score_module):
    async def fake_additional(question, contexts, answers, reference, model, embedding_provider, embedding_model):
        return [{"rouge_score": 0.5, "semantic_score": 0.9}]

    monkeypatch.setattr(score_module, "get_additional_metrics", fake_additional)
    data = {"question": "q", "context": json.dumps(["c"]), "answer": json.dumps(["a"]), "reference": "ref",
            "model": TEST_MODEL, "mode": json.dumps(["vector"])}
    body = client.post("/additional_metrics", data=data).json()
    _assert_envelope(body)
    assert body["data"] == {"vector": {"rouge_score": 0.5, "semantic_score": 0.9}}


# --- delete / SSE ----------------------------------------------------------------

def test_delete_document_and_entities(client, creds, fake_graph, monkeypatch, score_module):
    seen = {}

    class FakeDataAccess:
        def __init__(self, graph):
            pass

        def delete_file_from_graph(self, filenames, source_types, delete_entities, merged_dir, uri):
            seen.update(filenames=filenames, source_types=source_types, delete_entities=delete_entities)
            return 1

    monkeypatch.setattr(score_module, "graphDBdataAccess", FakeDataAccess)
    data = {**creds, "filenames": json.dumps(["a.txt"]), "source_types": json.dumps(["local file"]),
            "deleteEntities": "true"}
    body = client.post("/delete_document_and_entities", data=data).json()
    _assert_envelope(body)
    assert body["message"] == "Deleted 1 documents with entities from database"
    assert json.loads(seen["filenames"]) == ["a.txt"]


def test_document_status_without_session_is_401(client):
    """Status endpoints read credentials from the encrypted session cookie; none -> 401."""
    client.cookies.clear()
    resp = client.get("/document_status/a.txt")
    assert resp.status_code == 401
