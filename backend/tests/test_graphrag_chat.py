"""Chat on neo4j-graphrag (src/graphrag_chat.py) and the EXTRACTION_ENGINE switch in QA_RAG."""
from types import SimpleNamespace

import numpy as np
import pytest
from langchain_core.messages import AIMessage, HumanMessage
from neo4j_graphrag.llm.types import LLMResponse, LLMUsage
from neo4j_graphrag.types import RetrieverResultItem

import src.QA_integration as qa
from src import graphrag_chat as gc
from src.extraction.llm_factory import GraphragLLM
from src.shared.constants import CHAT_MODE_CONFIG_MAP


class FakeLLM:
    supports_structured_output = False

    def __init__(self, answer="An answer."):
        self.answer, self.calls = answer, []

    def invoke(self, input, message_history=None, system_instruction=None):
        self.calls.append({"input": input, "history": message_history, "system": system_instruction})
        return LLMResponse(content=self.answer, usage=LLMUsage(total_tokens=11))


class FakeEmbeddings:
    """2-d vectors: texts containing 'acme' point one way, everything else the other."""

    def _vec(self, text):
        return [1.0, 0.0] if "acme" in text.lower() else [0.0, 1.0]

    def embed_query(self, text):
        return self._vec(text)

    def embed_documents(self, texts):
        return [self._vec(t) for t in texts]


class _NoHistory:
    def clear(self): pass
    def add_user_message(self, m): pass
    def add_message(self, m): pass


def settings(mode):
    s = dict(CHAT_MODE_CONFIG_MAP[mode])
    s["mode"] = mode
    return s


# --- small helpers -------------------------------------------------------------------

def test_escape_lucene():
    assert gc.escape_lucene('Who founded "Acme"? (CEO: Maria)') == "Who founded Acme CEO Maria"
    assert gc.escape_lucene("???") == ""


def test_to_llm_messages_and_transform_question():
    msgs = [HumanMessage(content="Who founded Acme?"), AIMessage(content="Maria Chen."),
            HumanMessage(content="Where is she based?")]
    assert gc.to_llm_messages(msgs[:2]) == [{"role": "user", "content": "Who founded Acme?"},
                                             {"role": "assistant", "content": "Maria Chen."}]
    llm = FakeLLM("Maria Chen location")
    assert gc.transform_question(llm, msgs[:1]) == ("Who founded Acme?", 0)  # first message: no LLM call
    assert llm.calls == []
    assert gc.transform_question(llm, msgs) == ("Maria Chen location", 11)
    assert llm.calls[0]["history"] == gc.to_llm_messages(msgs[:2])
    assert llm.calls[0]["system"] == qa.QUESTION_TRANSFORM_TEMPLATE


def test_compress_keeps_similar_pieces_sorted():
    docs = [gc.RetrievedDoc("weather report", {"source": "a"}), gc.RetrievedDoc("Acme builds robots", {"source": "b"})]
    kept = gc.compress(docs, "tell me about acme", FakeEmbeddings())
    assert [d.page_content for d in kept] == ["Acme builds robots"]  # orthogonal piece has similarity 0
    assert kept[0].state["query_similarity_score"] == pytest.approx(1.0)
    assert gc.compress([], "q", FakeEmbeddings()) == []


def test_compress_top_20_limit():
    docs = [gc.RetrievedDoc(f"acme fact {i}", {}) for i in range(30)]
    assert len(gc.compress(docs, "acme", FakeEmbeddings())) == gc.COMPRESSION_TOP_K


def test_split_long_text():
    text = "word " * 7000
    parts = gc._split(text, size=3000)
    assert len(parts) == 3 and "".join(parts).split() == text.split()


# --- retrieval ------------------------------------------------------------------------

class FakeRetriever:
    def __init__(self, items):
        self.items, self.kwargs = items, None

    def search(self, **kwargs):
        self.kwargs = kwargs
        return SimpleNamespace(items=self.items)


def _items(*scores):
    return [RetrieverResultItem(content=f"text {s}", metadata={"score": s, "doc_metadata": {"source": f"doc{s}"}})
            for s in scores]


def test_retrieve_vector_mode_filters_documents_and_threshold(monkeypatch):
    r = FakeRetriever(_items(0.9, 0.4))
    monkeypatch.setattr(gc, "make_retriever", lambda graph, s, e: r)
    docs = gc.retrieve(None, settings("vector"), "q", ["a.txt"], gc.LangChainEmbedder(FakeEmbeddings()))
    assert [d.metadata["source"] for d in docs] == ["doc0.9"]  # 0.4 < 0.5 threshold
    assert r.kwargs["filters"] == {"fileName": {"$in": ["a.txt"]}}
    assert r.kwargs["top_k"] == CHAT_MODE_CONFIG_MAP["vector"]["top_k"]  # configured top_k (LangChain uses 4)


def test_retrieve_hybrid_mode_escapes_text_and_embeds_original(monkeypatch):
    r = FakeRetriever(_items(0.8))
    monkeypatch.setattr(gc, "make_retriever", lambda graph, s, e: r)
    gc.retrieve(None, settings("fulltext"), "Who leads Acme?", [], gc.LangChainEmbedder(FakeEmbeddings()))
    assert r.kwargs["query_text"] == "Who leads Acme"
    assert r.kwargs["query_vector"] == [1.0, 0.0]  # embedding of the original question
    assert "filters" not in r.kwargs


def test_make_retriever_picks_class_per_mode(monkeypatch):
    made = []
    monkeypatch.setattr(gc, "VectorCypherRetriever", lambda **kw: made.append(("vector", kw["index_name"])))
    monkeypatch.setattr(gc, "HybridCypherRetriever",
                        lambda **kw: made.append(("hybrid", kw["vector_index_name"], kw["fulltext_index_name"])))
    graph = SimpleNamespace(_driver=object(), _database="neo4j")
    for mode in ("vector", "graph_vector", "entity_vector", "fulltext", "graph_vector_fulltext", "global_vector"):
        gc.make_retriever(graph, settings(mode), None)
    assert made == [("vector", "vector"), ("vector", "vector"), ("vector", "entity_vector"),
                    ("hybrid", "vector", "keyword"), ("hybrid", "vector", "keyword"),
                    ("hybrid", "community_vector", "community_keyword")]


def test_result_formatter_renders_map_text_as_yaml():
    record = {"text": {"Person": ["Maria Chen"], "Company": ["Acme Robotics"]}, "score": 0.9,
              "metadata": {"entities": [{"entityids": "e1"}]}}
    item = gc._result_formatter(record)
    assert isinstance(item.content, str) and "Maria Chen" in item.content and "Company" in item.content
    assert item.metadata == {"score": 0.9, "doc_metadata": {"entities": [{"entityids": "e1"}]}}


# --- full chat responses -----------------------------------------------------------------

@pytest.fixture
def fake_engine(monkeypatch):
    llm = FakeLLM("Maria Chen and David Okafor founded Acme Robotics.")
    monkeypatch.setattr(gc, "get_graphrag_llm", lambda model: GraphragLLM(llm, "fake-model", "fake", False))
    monkeypatch.setattr(gc, "load_embedding_model", lambda p, m: (FakeEmbeddings(), 2))
    monkeypatch.setattr(gc, "summarize_in_background", lambda *a: None)
    return llm


def test_chat_response_shape_matches_langchain_engine(fake_engine, monkeypatch):
    chunk_meta = {"source": "acme.txt", "chunkdetails": [{"id": "c1", "score": 0.91}],
                  "entities": {"entityids": ["e1"], "relationshipids": ["r1"]}}
    monkeypatch.setattr(gc, "retrieve", lambda *a, **k: [gc.RetrievedDoc("Acme was founded by Maria Chen", chunk_meta)])
    messages = [HumanMessage(content="Who founded Acme?")]
    out = gc.process_chat_response(messages, _NoHistory(), "Who founded Acme?", "openai_gpt_6_luna", None, [],
                                   settings("graph_vector"))
    assert out["message"] == "Maria Chen and David Okafor founded Acme Robotics."
    info = out["info"]
    assert set(info) == {"sources", "model", "nodedetails", "total_tokens", "response_time", "mode", "entities",
                         "metric_details"}  # same keys as QA_integration.process_chat_response
    # a set, exactly like the LangChain engine (format_documents); FastAPI serialises it as a list
    assert list(info["sources"]) == ["acme.txt"] and info["nodedetails"]["chunkdetails"][0]["id"] == "c1"
    assert {k: set(v) for k, v in info["entities"].items()} == {"entityids": {"e1"}, "relationshipids": {"r1"}}
    assert info["total_tokens"] == 11 and info["model"] == "fake-model"
    system = fake_engine.calls[-1]["system"]
    assert "Acme was founded by Maria Chen" in system and "acme.txt" in system  # context in the prompt
    assert isinstance(messages[-1], AIMessage)


def test_chat_response_community_and_entity_modes(fake_engine, monkeypatch):
    community = {"communitydetails": [{"id": "0-1", "summary": "Acme community"}]}
    monkeypatch.setattr(gc, "retrieve", lambda *a, **k: [gc.RetrievedDoc("Acme community summary", community)])
    out = gc.process_chat_response([HumanMessage(content="acme?")], _NoHistory(), "acme?", "m", None, [],
                                   settings("global_vector"))
    assert out["info"]["nodedetails"]["communitydetails"] == [{"id": "0-1", "summary": "Acme community"}]

    entity = {"entities": [{"entityids": "e7"}]}
    monkeypatch.setattr(gc, "retrieve", lambda *a, **k: [gc.RetrievedDoc("Acme entity", entity)])
    out = gc.process_chat_response([HumanMessage(content="acme?")], _NoHistory(), "acme?", "m", None, [],
                                   settings("entity_vector"))
    assert set(out["info"]["nodedetails"]["entitydetails"]["entityids"]) == {"e7"}


def test_chat_response_no_documents_and_retrieval_error(fake_engine, monkeypatch):
    monkeypatch.setattr(gc, "retrieve", lambda *a, **k: [])
    out = gc.process_chat_response([HumanMessage(content="q")], _NoHistory(), "q", "m", None, [], settings("vector"))
    assert out["message"] == "I couldn't find any relevant documents to answer your question."

    def boom(*a, **k):
        raise RuntimeError("index missing")
    monkeypatch.setattr(gc, "retrieve", boom)
    out = gc.process_chat_response([HumanMessage(content="q")], _NoHistory(), "q", "m", None, [], settings("vector"))
    assert out["message"] == "I couldn't find any relevant documents to answer your question."


def test_graph_mode_text2cypher(fake_engine, monkeypatch):
    class FakeT2C:
        def __init__(self, **kw):
            self.kw = kw

        def get_search_results(self, query_text):
            rec = SimpleNamespace(data=lambda: {"p.id": "Maria Chen", "embedding": [0.1] * 200})
            return SimpleNamespace(records=[rec], metadata={"cypher": "MATCH (p:Person)\nRETURN p.id"})

    monkeypatch.setattr(gc, "Text2CypherRetriever", FakeT2C)
    graph = SimpleNamespace(_driver=object(), _database="neo4j", schema="Node properties: Person {id: STRING}")
    out = gc.process_graph_response("diffbot", graph, "Who is the CEO?", [HumanMessage(content="Who is the CEO?")],
                                    _NoHistory())
    assert out["message"] == "Maria Chen and David Okafor founded Acme Robotics."
    assert out["info"]["cypher_query"] == "MATCH (p:Person) RETURN p.id"
    assert out["info"]["context"] == [{"p.id": "Maria Chen"}]  # embedding list sanitized away
    assert set(out["info"]) == {"model", "cypher_query", "context", "mode", "response_time", "metric_details"}
    assert "Maria Chen" in fake_engine.calls[-1]["input"]  # QA prompt carries the context


def test_graph_mode_invalid_cypher_gives_clean_reply(fake_engine, monkeypatch):
    class BadT2C:
        def __init__(self, **kw): pass

        def get_search_results(self, query_text):
            raise RuntimeError("Refusing to execute non-read-only Cypher")

    monkeypatch.setattr(gc, "Text2CypherRetriever", BadT2C)
    graph = SimpleNamespace(_driver=object(), _database="neo4j", schema="")
    out = gc.process_graph_response("m", graph, "delete everything", [HumanMessage(content="x")], _NoHistory())
    assert out["message"] == "Something went wrong" and out["info"]["mode"] == "graph"


# --- engine switch in QA_RAG -----------------------------------------------------------------

@pytest.fixture
def qa_rag_env(monkeypatch):
    calls = []
    monkeypatch.setattr(qa, "create_neo4j_chat_message_history", lambda *a: SimpleNamespace(messages=[]))
    monkeypatch.setattr(qa, "process_chat_response", lambda *a, **k: calls.append("langchain-chat") or {"info": {}})
    monkeypatch.setattr(qa, "process_graph_response", lambda *a, **k: calls.append("langchain-graph") or {"info": {}})
    monkeypatch.setattr(gc, "process_chat_response", lambda *a, **k: calls.append("graphrag-chat") or {"info": {}})
    monkeypatch.setattr(gc, "process_graph_response", lambda *a, **k: calls.append("graphrag-graph") or {"info": {}})
    return calls


@pytest.mark.parametrize("engine,model,expected", [
    ("langchain", "openai_gpt_6_luna", ["langchain-chat", "langchain-graph"]),
    ("graphrag", "openai_gpt_6_luna", ["graphrag-chat", "graphrag-graph"]),
    ("graphrag", "diffbot", ["graphrag-chat", "graphrag-graph"]),  # Diffbot chats with its chat model
])
def test_qa_rag_routes_by_extraction_engine(qa_rag_env, monkeypatch, engine, model, expected):
    monkeypatch.setenv("EXTRACTION_ENGINE", engine)
    qa.QA_RAG(None, model, "q", "[]", "vector", uri="neo4j://x")
    qa.QA_RAG(None, model, "q", "[]", "graph", uri="neo4j://x")
    assert qa_rag_env == expected


def test_summary_thread_keeps_graph_alive_until_saved(monkeypatch):
    """The summary thread must hold the graph so Neo4jGraph.__del__ cannot close the driver mid-save."""
    import gc as pygc
    import threading
    import weakref
    from src import QA_integration

    release = threading.Event()
    saved = []

    class Graph:
        pass

    class SlowLLM:
        def invoke(self, *a, **k):
            release.wait(5)
            return type("R", (), {"content": "summary"})()

    monkeypatch.setattr(QA_integration, "save_summary", lambda history, text: saved.append(text) or True)
    graph = Graph()
    ref = weakref.ref(graph)
    thread = gc.summarize_in_background(_NoHistory(), [HumanMessage(content="hi")], SlowLLM(), graph)
    del graph
    pygc.collect()
    assert ref() is not None, "graph was collected while the summary was still running"
    release.set()
    thread.join(5)
    assert saved == ["summary"]
