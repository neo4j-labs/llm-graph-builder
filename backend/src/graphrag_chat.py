"""Chat on neo4j-graphrag (EXTRACTION_ENGINE=graphrag).

Same pipeline and response shape as the LangChain chat in QA_integration.py, so the frontend
is unchanged; only the retrieval and LLM calls run on neo4j-graphrag:

  1. question rewrite with the chat history (QUESTION_TRANSFORM_TEMPLATE)        graphrag LLM
  2. retrieval with the mode's own Cypher retrieval query                          VectorCypherRetriever /
                                                                                   HybridCypherRetriever
  3. score threshold (CHAT_SEARCH_KWARG_SCORE_THRESHOLD)
  4. compression: split to CHAT_DOC_SPLIT_SIZE tokens, keep the 20 pieces most similar to the
     question above CHAT_EMBEDDING_FILTER_SCORE_THRESHOLD (same as LangChain's EmbeddingsFilter)
  5. answer with CHAT_SYSTEM_TEMPLATE + chat history                               graphrag LLM
  6. history summary in a background thread                                        graphrag LLM

Graph mode uses Text2CypherRetriever (EXPLAIN check: only read-only Cypher runs, READ routing),
then answers with the same QA prompt as LangChain's GraphCypherQAChain.

Difference to the LangChain chat (intended): the mode's configured `top_k` is used. LangChain's
retriever reads `k`, not `top_k`, so the LangChain chat always retrieves 4 results.
"""
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import numpy as np
import tiktoken
from neo4j_graphrag.embeddings.base import Embedder
from neo4j_graphrag.retrievers import HybridCypherRetriever, Text2CypherRetriever, VectorCypherRetriever
from neo4j_graphrag.types import RetrieverResultItem

from src.extraction.llm_factory import get_graphrag_llm
from src.shared.common_fn import get_value_from_env, load_embedding_model
from src.shared.constants import (CHAT_DOC_SPLIT_SIZE, CHAT_EMBEDDING_FILTER_SCORE_THRESHOLD,
                                  CHAT_SEARCH_KWARG_SCORE_THRESHOLD, CHAT_SYSTEM_TEMPLATE,
                                  QUESTION_TRANSFORM_TEMPLATE)

COMPRESSION_TOP_K = 20  # LangChain EmbeddingsFilter default `k`
GRAPH_MODE_TOP_K = 3  # same as GraphCypherQAChain(top_k=3)
SUMMARY_INSTRUCTION = "Summarize the above chat messages into a concise message..."
_LUCENE_SPECIAL = ["+", "-", "&", "|", "!", "(", ")", "{", "}", "[", "]", "^", '"', "~", "*", "?", ":", "\\", "/"]

# Based on LangChain's CYPHER_QA_TEMPLATE (same wording, neutral example) so graph-mode answers read the same.
GRAPH_QA_TEMPLATE = """You are an assistant that helps to form nice and human understandable answers.
The information part contains the provided information that you must use to construct an answer.
The provided information is authoritative, you must never doubt it or try to use your internal knowledge to correct it.
Make the answer sound as a response to the question. Do not mention that you based the result on the given information.
Here is an example:

Question: Who works at Acme Corp?
Context:[person:Alice Smith, person:Bob Lee]
Helpful Answer: Alice Smith and Bob Lee work at Acme Corp.

Follow this example when generating answers.
If the provided information is empty, say that you don't know the answer.
Information:
{context}

Question: {question}
Helpful Answer:"""


class LangChainEmbedder(Embedder):
    """neo4j-graphrag Embedder over the app's embedding model (src/shared/common_fn.load_embedding_model)."""

    def __init__(self, embeddings: Any) -> None:
        super().__init__()
        self._embeddings = embeddings

    def embed_query(self, text: str) -> list[float]:
        return list(self._embeddings.embed_query(text))


@dataclass
class RetrievedDoc:
    """The attributes format_documents / get_sources_and_chunks read from a retrieved document."""
    page_content: str
    metadata: dict
    state: dict = field(default_factory=dict)


def escape_lucene(text: str) -> str:
    """Same as langchain_neo4j's remove_lucene_chars: neo4j-graphrag passes the text to the
    full-text index unescaped, so '?' or ':' in a question would be a Lucene syntax error."""
    for char in _LUCENE_SPECIAL:
        text = text.replace(char, " ")
    return " ".join(text.split())


def message_text(message: Any) -> str:
    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part.get("text", "") if isinstance(part, dict) else str(part) for part in content)
    return str(content)


def to_llm_messages(messages: list) -> list[dict]:
    """LangChain chat-history messages -> neo4j-graphrag LLMMessage dicts."""
    roles = {"human": "user", "ai": "assistant", "system": "system"}
    out = []
    for m in messages:
        role = roles.get(getattr(m, "type", ""), "user")
        text = message_text(m)
        if text:
            out.append({"role": role, "content": text})
    return out


def _total_tokens(response: Any) -> int:
    usage = getattr(response, "usage", None)
    if usage is None:
        return 0
    if usage.total_tokens is not None:
        return usage.total_tokens
    return (usage.request_tokens or 0) + (usage.response_tokens or 0)


def transform_question(llm: Any, messages: list) -> tuple[str, int]:
    """First message: the question as is. Later: an LLM-written search query from the history."""
    question = message_text(messages[-1])
    if len(messages) <= 1:
        return question, 0
    response = llm.invoke(question, message_history=to_llm_messages(messages[:-1]),
                          system_instruction=QUESTION_TRANSFORM_TEMPLATE)
    rewritten = (response.content or "").strip()
    return rewritten or question, _total_tokens(response)


def _result_formatter(record: Any) -> RetrieverResultItem:
    # The mode retrieval queries RETURN text, score, metadata (same contract as LangChain Neo4jVector).
    # entity_vector returns `text` as a map: render it as YAML text exactly like Neo4jVector does.
    from langchain_neo4j.vectorstores.neo4j_vector import dict_to_yaml_str

    text = record.get("text")
    if isinstance(text, dict):
        text = dict_to_yaml_str(text)
    return RetrieverResultItem(content=text or "",
                               metadata={"score": record.get("score"), "doc_metadata": record.get("metadata") or {}})


def make_retriever(graph: Any, chat_mode_settings: dict, embedder: Embedder):
    driver, database = graph._driver, graph._database
    if chat_mode_settings.get("keyword_index"):
        return HybridCypherRetriever(driver=driver, vector_index_name=chat_mode_settings["index_name"],
                                     fulltext_index_name=chat_mode_settings["keyword_index"],
                                     retrieval_query=chat_mode_settings["retrieval_query"], embedder=embedder,
                                     result_formatter=_result_formatter, neo4j_database=database)
    return VectorCypherRetriever(driver=driver, index_name=chat_mode_settings["index_name"],
                                 retrieval_query=chat_mode_settings["retrieval_query"], embedder=embedder,
                                 result_formatter=_result_formatter, neo4j_database=database)


def retrieve(graph: Any, chat_mode_settings: dict, query: str, document_names: list, embedder: Embedder,
             score_threshold: float = CHAT_SEARCH_KWARG_SCORE_THRESHOLD) -> list[RetrievedDoc]:
    retriever = make_retriever(graph, chat_mode_settings, embedder)
    top_k = chat_mode_settings["top_k"]
    ef_ratio = get_value_from_env("EFFECTIVE_SEARCH_RATIO", 5, "int")
    query_vector = embedder.embed_query(query)
    if chat_mode_settings.get("keyword_index"):
        keyword_query = escape_lucene(query) or "*"
        result = retriever.search(query_text=keyword_query, query_vector=query_vector, top_k=top_k,
                                  effective_search_ratio=ef_ratio)
    else:
        filters = None
        if document_names and chat_mode_settings.get("document_filter"):
            filters = {"fileName": {"$in": document_names}}
        result = retriever.search(query_vector=query_vector, top_k=top_k, effective_search_ratio=ef_ratio,
                                  filters=filters)
    docs = []
    for item in result.items:
        score = item.metadata.get("score")
        if score is not None and score >= score_threshold:
            docs.append(RetrievedDoc(page_content=item.content, metadata=item.metadata.get("doc_metadata") or {}))
    logging.info("graphrag retrieval: %d of %d results above score %.2f (mode=%s, top_k=%d)",
                 len(docs), len(result.items), score_threshold, chat_mode_settings.get("mode"), top_k)
    return docs


_ENCODING = None


def _split(text: str, size: int = CHAT_DOC_SPLIT_SIZE) -> list[str]:
    """Token split like LangChain's TokenTextSplitter (gpt2 encoding, no overlap)."""
    global _ENCODING
    if _ENCODING is None:
        _ENCODING = tiktoken.get_encoding("gpt2")
    ids = _ENCODING.encode(text, disallowed_special=())
    if len(ids) <= size:
        return [text]
    return [_ENCODING.decode(ids[i:i + size]) for i in range(0, len(ids), size)]


def compress(docs: list[RetrievedDoc], query: str, embeddings: Any) -> list[RetrievedDoc]:
    """Split, then keep the COMPRESSION_TOP_K pieces most similar to the query above the threshold."""
    pieces = [RetrievedDoc(page_content=part, metadata=d.metadata) for d in docs for part in _split(d.page_content)]
    if not pieces:
        return []
    doc_vectors = np.array(embeddings.embed_documents([p.page_content for p in pieces]), dtype=float)
    query_vector = np.array(embeddings.embed_query(query), dtype=float)
    norms = np.linalg.norm(doc_vectors, axis=1) * np.linalg.norm(query_vector)
    similarity = np.divide(doc_vectors @ query_vector, norms, out=np.zeros(len(pieces)), where=norms > 0)
    kept = []
    for i in np.argsort(similarity)[::-1][:COMPRESSION_TOP_K]:
        if similarity[i] > CHAT_EMBEDDING_FILTER_SCORE_THRESHOLD:
            pieces[i].state["query_similarity_score"] = float(similarity[i])
            kept.append(pieces[i])
    return kept


def summarize_in_background(history: Any, messages: list, llm: Any, graph: Any = None) -> threading.Thread:
    from src.QA_integration import save_summary

    # history only holds graph._driver; Neo4jGraph.__del__ closes that driver once the
    # request drops its last reference. Keeping `graph` in this closure keeps the driver
    # open until the summary is saved (the LangChain path passes graph for the same reason).
    def run(_keep_alive=graph):
        start = time.time()
        try:
            response = llm.invoke(SUMMARY_INSTRUCTION, message_history=to_llm_messages(messages))
            if save_summary(history, response.content or ""):
                logging.info("Chat History summarized (graphrag) in %.2f seconds", time.time() - start)
        except Exception as e:  # noqa: BLE001 - summary is best effort, never fail the chat
            logging.error("An error occurred while summarizing messages (graphrag): %s", e, exc_info=True)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def process_chat_response(messages, history, question, model, graph, document_names, chat_mode_settings,
                          embedding_provider=None, embedding_model=None):
    """graphrag counterpart of QA_integration.process_chat_response (same response shape)."""
    from langchain_core.messages import AIMessage

    from src.QA_integration import build_chat_result, chat_model_for, format_documents

    try:
        cfg = get_graphrag_llm(chat_model_for(model))
        llm = cfg.llm
        embeddings, _ = load_embedding_model(embedding_provider, embedding_model)
        embedder = LangChainEmbedder(embeddings)
        start = time.time()

        query, tokens = transform_question(llm, messages)
        if query != question:
            logging.info("Transformed question : %s", query)
        try:
            docs = retrieve(graph, chat_mode_settings, query, document_names, embedder)
            docs = compress(docs, query, embeddings)
        except Exception as e:  # same behaviour as the LangChain chat: log, answer "no documents"
            logging.error("Error retrieving documents (graphrag): %s", e)
            docs = None
        logging.info("Documents retrieved (graphrag) in %.2f seconds", time.time() - start)

        if docs:
            formatted_docs, sources, entitydetails, communities = format_documents(docs, model, chat_mode_settings)
            response = llm.invoke(f"User question: {question}", message_history=to_llm_messages(messages[:-1]),
                                  system_instruction=CHAT_SYSTEM_TEMPLATE.format(context=formatted_docs))
            content = response.content or ""
            tokens += _total_tokens(response)
            result = build_chat_result(docs, sources, entitydetails, communities, chat_mode_settings)
        else:
            content = "I couldn't find any relevant documents to answer your question."
            result = {"sources": list(), "nodedetails": list(), "entities": list()}
            formatted_docs = ""

        messages.append(AIMessage(content=content))
        summarize_in_background(history, messages, llm, graph)
        return {
            "session_id": "",
            "message": content,
            "info": {
                "sources": result["sources"],
                "model": cfg.model_name,
                "nodedetails": result["nodedetails"],
                "total_tokens": tokens,
                "response_time": 0,
                "mode": chat_mode_settings["mode"],
                "entities": result["entities"],
                "metric_details": {"question": question, "contexts": formatted_docs, "answer": content},
            },
            "user": "chatbot",
        }
    except Exception as e:
        logging.exception("Error processing chat response (graphrag): %s", e)
        return {
            "session_id": "",
            "message": "Something went wrong",
            "info": {"metrics": [], "sources": [], "nodedetails": [], "total_tokens": 0, "response_time": 0,
                     "error": f"{type(e).__name__}: {e}", "mode": chat_mode_settings["mode"], "entities": [],
                     "metric_details": {}},
            "user": "chatbot",
        }


def _sanitize(value: Any) -> Any:
    """Drop embeddings / very long lists from Cypher results (like Neo4jGraph(sanitize=True))."""
    from langchain_neo4j.graphs.neo4j_graph import _value_sanitize

    return _value_sanitize(value)


def process_graph_response(model, graph, question, messages, history):
    """graphrag counterpart of QA_integration.process_graph_response (Text2CypherRetriever)."""
    from langchain_core.messages import AIMessage

    from src.QA_integration import chat_model_for

    model_version: Optional[str] = None
    try:
        cfg = get_graphrag_llm(chat_model_for(model))
        model_version = cfg.model_name
        retriever = Text2CypherRetriever(driver=graph._driver, llm=cfg.llm,
                                         neo4j_schema=getattr(graph, "schema", None) or None,
                                         neo4j_database=graph._database)
        cypher_query, context = "", []
        try:
            raw = retriever.get_search_results(query_text=question)
            cypher_query = raw.metadata.get("cypher", "") if raw.metadata else ""
            context = [row for row in (_sanitize(r.data()) for r in raw.records[:GRAPH_MODE_TOP_K]) if row]
        except Exception as e:  # invalid or non-read-only Cypher: same reply as the LangChain chat
            logging.error("An error occurred while getting the graph response (graphrag): %s", e)
            content = "Something went wrong"
        else:
            response = cfg.llm.invoke(GRAPH_QA_TEMPLATE.format(context=json.dumps(context, default=str),
                                                               question=question))
            content = response.content or "Something went wrong"

        messages.append(AIMessage(content=content))
        summarize_in_background(history, messages, cfg.llm, graph)
        return {
            "session_id": "",
            "message": content,
            "info": {
                "model": model_version or "N/A",
                "cypher_query": " ".join(cypher_query.split()),
                "context": context,
                "mode": "graph",
                "response_time": 0,
                "metric_details": {"question": question, "contexts": context, "answer": content},
            },
            "user": "chatbot",
        }
    except Exception as e:
        logging.exception("Error processing graph response (graphrag): %s", e)
        return {
            "session_id": "",
            "message": "Something went wrong",
            "info": {"model": model_version or "N/A", "cypher_query": "", "context": "", "mode": "graph",
                     "response_time": 0, "error": f"{type(e).__name__}: {e}"},
            "user": "chatbot",
        }
