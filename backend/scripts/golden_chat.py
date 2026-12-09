"""Golden chat comparison: LangChain vs neo4j-graphrag chat engine, every chat mode.

Runs each question in tests/golden/chat_questions.json through all chat modes with both
engines (same model, same database, fresh conversation per question) and scores answers by
whether they contain the expected names. Writes JSON + a markdown summary to docs/baseline/.

Needs a Neo4j with APOC + GDS (communities) and real LLM keys in backend/.env.

  # 1. load the golden documents and run all post-processing (once per database)
  python scripts/golden_chat.py --prepare --model openai_gpt_6_luna
  # 2. compare the engines
  python scripts/golden_chat.py --model openai_gpt_6_luna

NEO4J_URI / NEO4J_USERNAME / NEO4J_PASSWORD / NEO4J_DATABASE are read from the environment.
"""
import argparse
import base64
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))
os.chdir(BACKEND_DIR)

from dotenv import dotenv_values  # noqa: E402

for _k, _v in dotenv_values(BACKEND_DIR / ".env").items():  # .env fills only what the shell didn't set
    if _v and _k not in os.environ:
        os.environ[_k] = _v
# Keep the run local and side-effect free.
os.environ.update(GCS_FILE_CACHE="False", TRACK_USER_USAGE="False", AUTHENTICATION_REQUIRED="False",
                  GCP_LOG_METRICS_ENABLED="False")

GOLDEN_DIR = BACKEND_DIR / "tests" / "golden"
OUT_DIR = BACKEND_DIR.parent / "docs" / "baseline"
MODES = ["vector", "fulltext", "entity_vector", "graph_vector", "graph_vector_fulltext", "global_vector", "graph"]
POST_PROCESSING = ["materialize_text_chunk_similarities", "enable_hybrid_search_and_fulltext_search_in_bloom",
                   "materialize_entity_similarities", "enable_communities"]


def creds():
    return {"uri": os.environ["NEO4J_URI"], "userName": os.getenv("NEO4J_USERNAME", "neo4j"),
            "password": base64.b64encode(os.environ["NEO4J_PASSWORD"].encode()).decode(),
            "database": os.getenv("NEO4J_DATABASE", "neo4j")}


def embedding_settings():
    return (os.getenv("EMBEDDING_PROVIDER") or "sentence-transformer",
            os.getenv("EMBEDDING_MODEL") or "all-MiniLM-L6-v2")


def prepare(model):
    """Load the golden documents through the real API (upload, extract, post-processing)."""
    from fastapi.testclient import TestClient

    import score

    client = TestClient(score.app, base_url="https://testserver")
    c = creds()
    provider, emb_model = embedding_settings()
    assert client.post("/connect", data=c).json()["status"] == "Success"
    manifest = json.loads((GOLDEN_DIR / "chat_questions.json").read_text())
    for rel in manifest["documents"]:
        path = GOLDEN_DIR / rel
        data = {**c, "chunkNumber": "1", "totalChunks": "1", "originalname": path.name, "model": model,
                "uploadId": "golden-chat-" + "".join(ch if ch.isalnum() else "-" for ch in path.stem)}
        with open(path, "rb") as fh:
            body = client.post("/upload", data=data, files={"file": (path.name, fh)}).json()
        assert body["status"] == "Success", body
        t0 = time.time()
        body = client.post("/extract", data={**c, "model": model, "source_type": "local file", "file_name": path.name,
                                             "token_chunk_size": "200", "chunk_overlap": "20", "chunks_to_combine": "1",
                                             "embedding_provider": provider, "embedding_model": emb_model}).json()
        assert body["status"] == "Success", body
        print(f"extracted {path.name}: {body['data'].get('entityNodeCount')} entities in {time.time() - t0:.1f}s")
    body = client.post("/post_processing", data={**c, "tasks": json.dumps(POST_PROCESSING),
                                                 "embedding_provider": provider, "embedding_model": emb_model}).json()
    print("post-processing:", body.get("status"), body.get("message", ""))


class _NoHistory:
    """Chat history stand-in: each question runs as a fresh conversation."""
    def clear(self): pass
    def add_user_message(self, m): pass
    def add_message(self, m): pass


def run_one(engine, mode, question, model):
    from langchain_core.messages import HumanMessage
    from langchain_neo4j import Neo4jGraph

    import src.QA_integration as qa
    from src import graphrag_chat as gc
    from src.entities.user_credential import Neo4jCredentials
    from src.shared.common_fn import create_graph_database_connection

    c = creds()
    credentials = Neo4jCredentials(uri=c["uri"], userName=c["userName"], password=os.environ["NEO4J_PASSWORD"],
                                   database=c["database"])
    provider, emb_model = embedding_settings()
    messages = [HumanMessage(content=question)]
    t0 = time.time()
    if mode == "graph":
        graph = Neo4jGraph(url=credentials.uri, username=credentials.userName, password=credentials.password,
                           database=credentials.database, sanitize=True, refresh_schema=True)
        out = (gc.process_graph_response(model, graph, question, messages, _NoHistory()) if engine == "graphrag"
               else qa.process_graph_response(model, graph, question, messages, _NoHistory()))
    else:
        graph = create_graph_database_connection(credentials)
        settings = qa.get_chat_mode_settings(mode=mode)
        out = (gc.process_chat_response(messages, _NoHistory(), question, model, graph, [], settings, provider, emb_model)
               if engine == "graphrag" else
               qa.process_chat_response(messages, _NoHistory(), question, model, graph, [], settings, None,
                                        credentials.uri, provider, emb_model))
    elapsed = time.time() - t0
    graph.close()
    info = out.get("info", {})
    nd = info.get("nodedetails") or {}
    nd = nd if isinstance(nd, dict) else {}
    return {"answer": out.get("message", ""), "seconds": round(elapsed, 2), "tokens": info.get("total_tokens", 0),
            "error": info.get("error"), "chunks": len(nd.get("chunkdetails") or []),
            "entities": len((nd.get("entitydetails") or {}).get("entityids", []) if isinstance(nd.get("entitydetails"), dict) else nd.get("entitydetails") or []),
            "communities": len(nd.get("communitydetails") or []), "cypher": info.get("cypher_query", "")}


def answer_score(answer, expected):
    a = (answer or "").lower()
    return sum(1 for e in expected if e.lower() in a) / len(expected)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", required=True)
    ap.add_argument("--prepare", action="store_true", help="load golden docs + post-processing, then exit")
    ap.add_argument("--modes", nargs="*", default=MODES)
    ap.add_argument("--engines", nargs="*", default=["langchain", "graphrag"])
    args = ap.parse_args()
    if args.prepare:
        prepare(args.model)
        return

    import src.QA_integration as qa
    from src import graphrag_chat as gc
    qa.summarize_and_log = lambda *a, **k: False  # no history summaries during the benchmark
    gc.summarize_in_background = lambda *a, **k: None

    questions = json.loads((GOLDEN_DIR / "chat_questions.json").read_text())["questions"]
    rows = []
    for mode in args.modes:
        for engine in args.engines:
            for q in questions:
                try:
                    r = run_one(engine, mode, q["question"], args.model)
                except Exception as e:  # keep going
                    r = {"answer": "", "seconds": 0, "tokens": 0, "error": f"{type(e).__name__}: {e}", "chunks": 0,
                         "entities": 0, "communities": 0, "cypher": ""}
                r.update(engine=engine, mode=mode, id=q["id"], score=answer_score(r["answer"], q["expected"]))
                rows.append(r)
                print(f"{mode:22s} {engine:9s} {q['id']:15s} score={r['score']:.2f} {r['seconds']:6.1f}s "
                      f"{'ERROR ' + str(r['error'])[:60] if r['error'] else ''}", flush=True)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_json = OUT_DIR / f"golden_chat_{args.model}_{stamp}.json"
    out_json.write_text(json.dumps(rows, indent=2, default=str))
    lines = [f"# Golden chat comparison: model `{args.model}` ({stamp})", "",
             "Score = share of expected names found in the answer (1.00 = all). Same model, same database.", "",
             "| mode | engine | avg score | answered fully | errors | avg seconds | avg chunks | avg entities | avg communities |",
             "|---|---|---|---|---|---|---|---|---|"]
    for mode in args.modes:
        for engine in args.engines:
            rs = [r for r in rows if r["mode"] == mode and r["engine"] == engine]
            if not rs:
                continue
            n = len(rs)
            lines.append(f"| {mode} | {engine} | {sum(r['score'] for r in rs) / n:.2f} | "
                         f"{sum(1 for r in rs if r['score'] == 1)}/{n} | {sum(1 for r in rs if r['error'])} | "
                         f"{sum(r['seconds'] for r in rs) / n:.1f} | {sum(r['chunks'] for r in rs) / n:.1f} | "
                         f"{sum(r['entities'] for r in rs) / n:.1f} | {sum(r['communities'] for r in rs) / n:.1f} |")
    out_md = OUT_DIR / f"golden_chat_{args.model}_{stamp}.md"
    out_md.write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    print(f"\nwrote {out_json}\nwrote {out_md}")


if __name__ == "__main__":
    main()
