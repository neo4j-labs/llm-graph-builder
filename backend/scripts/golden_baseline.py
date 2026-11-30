"""Golden-set extraction baseline.

Runs each document in tests/golden/manifest.json through a *running* backend's HTTP API
(the same calls the frontend makes: /upload or /url/scan, then /extract), then reads graph
statistics straight from Neo4j and writes them to docs/baseline/.

Run it once per extraction engine to compare them (the engine is a backend setting,
EXTRACTION_ENGINE; --engine only labels the output).

Needs: a running backend, a Neo4j it can reach, and a real LLM key configured in the backend.

Example:
  export NEO4J_URI=neo4j+s://xxxx.databases.neo4j.io NEO4J_USERNAME=neo4j NEO4J_PASSWORD=...
  python scripts/golden_baseline.py --base-url http://localhost:8000 \
      --model openai_gpt_6_luna --engine langchain

Optional: GOLDEN_BEARER_TOKEN=<Auth0 access token> when the backend has AUTHENTICATION_REQUIRED=true.
The script does not wipe the database. It deletes each document (and its entities) after
measuring it, unless --keep is given.
"""
import argparse
import base64
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import requests
from neo4j import GraphDatabase

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = BACKEND_DIR.parent
GOLDEN_DIR = BACKEND_DIR / "tests" / "golden"
OUT_DIR = REPO_DIR / "docs" / "baseline"
BASELINE_MD = REPO_DIR / "docs" / "baseline.md"
LEXICAL_LABELS = ["__Entity__", "Document", "Chunk", "__Community__", "Session", "Message"]
LEXICAL_RELS = ["PART_OF", "FIRST_CHUNK", "NEXT_CHUNK", "HAS_ENTITY", "SIMILAR", "IN_COMMUNITY", "PARENT_COMMUNITY"]

STATS_QUERY = """
MATCH (d:Document {fileName: $f})
OPTIONAL MATCH (d)<-[:PART_OF]-(c:Chunk)
WITH d, count(DISTINCT c) AS chunks
OPTIONAL MATCH (d)<-[:PART_OF]-(:Chunk)-[:HAS_ENTITY]->(e:__Entity__)
WITH d, chunks, collect(DISTINCT e) AS ents
RETURN d.status AS status, d.processingTime AS processing_time_s, d.token_usage AS token_usage,
       d.total_chunks AS total_chunks, chunks,
       size(ents) AS entities,
       size([x IN ents WHERE x.description IS NOT NULL AND trim(toString(x.description)) <> '']) AS with_description,
       size(ents) - size(apoc.coll.toSet([x IN ents | toLower(trim(toString(x.id)))])) AS duplicate_names
"""

LABELS_QUERY = """
MATCH (d:Document {fileName: $f})<-[:PART_OF]-(:Chunk)-[:HAS_ENTITY]->(e:__Entity__)
WITH DISTINCT e
UNWIND [l IN labels(e) WHERE NOT l IN $lexical] AS label
RETURN label, count(*) AS n ORDER BY n DESC, label
"""

RELS_QUERY = """
MATCH (d:Document {fileName: $f})<-[:PART_OF]-(:Chunk)-[:HAS_ENTITY]->(e:__Entity__)
WITH collect(DISTINCT e) AS ents
UNWIND ents AS a
MATCH (a)-[r]->(b) WHERE b IN ents AND NOT type(r) IN $lexical_rels
RETURN type(r) AS type, count(DISTINCT r) AS n ORDER BY n DESC, type
"""


def form_creds():
    uri = os.environ["NEO4J_URI"]
    return {
        "uri": uri,
        "userName": os.getenv("NEO4J_USERNAME", "neo4j"),
        "password": base64.b64encode(os.environ["NEO4J_PASSWORD"].encode()).decode(),
        "database": os.getenv("NEO4J_DATABASE", "neo4j"),
    }


def headers():
    token = os.getenv("GOLDEN_BEARER_TOKEN")
    return {"Authorization": f"Bearer {token}"} if token else {}


def post(base_url, path, data, files=None, timeout=3600):
    resp = requests.post(f"{base_url}{path}", data=data, files=files, headers=headers(), timeout=timeout)
    resp.raise_for_status()
    body = resp.json()
    if body.get("status") != "Success":
        raise RuntimeError(f"{path} failed: {json.dumps(body)[:500]}")
    return body


def create_source(base_url, creds, doc, model):
    """Create the Document node the way the frontend does. Returns (file_name, extract_fields)."""
    st = doc["source_type"]
    if st == "local file":
        path = GOLDEN_DIR / doc["path"]
        # Unique name so a run never collides with existing data.
        file_name = f"golden_{uuid.uuid4().hex[:6]}_{path.name}"
        data = {**creds, "chunkNumber": "1", "totalChunks": "1", "originalname": file_name,
                "model": model, "uploadId": f"golden-{uuid.uuid4().hex[:12]}"}
        with open(path, "rb") as fh:
            post(base_url, "/upload", data, files={"file": (file_name, fh)})
        return file_name, {"file_name": file_name}
    if st == "Wikipedia":
        body = post(base_url, "/url/scan", {**creds, "model": model, "source_type": st, "wiki_query": doc["wiki_query"]})
        file_name = body["file_name"][0]["fileName"]
        return file_name, {"file_name": file_name, "wiki_query": file_name, "language": doc.get("language", "en")}
    if st == "web-url":
        body = post(base_url, "/url/scan", {**creds, "model": model, "source_type": st, "source_url": doc["source_url"]})
        file_name = body["file_name"][0]["fileName"]
        return file_name, {"file_name": file_name, "source_url": doc["source_url"]}
    raise ValueError(f"unsupported source_type {st}")


def collect_stats(driver, database, file_name):
    with driver.session(database=database) as s:
        row = s.run(STATS_QUERY, f=file_name).single()
        labels = {r["label"]: r["n"] for r in s.run(LABELS_QUERY, f=file_name, lexical=LEXICAL_LABELS)}
        rels = {r["type"]: r["n"] for r in s.run(RELS_QUERY, f=file_name, lexical_rels=LEXICAL_RELS)}
    stats = dict(row) if row else {}
    ents = stats.get("entities") or 0
    stats["pct_with_description"] = round(100 * (stats.get("with_description") or 0) / ents, 1) if ents else 0.0
    stats["duplicate_rate_pct"] = round(100 * (stats.get("duplicate_names") or 0) / ents, 1) if ents else 0.0
    stats["relationships"] = sum(rels.values())
    stats["nodes_per_label"] = labels
    stats["rels_per_type"] = rels
    return stats


def delete_source(base_url, creds, file_name, source_type):
    post(base_url, "/delete_document_and_entities", {
        **creds, "filenames": json.dumps([file_name]), "source_types": json.dumps([source_type]),
        "deleteEntities": "true"})


def append_markdown(results, engine, model, json_path):
    lines = [
        f"\n### Golden run: engine=`{engine}` model=`{model}` ({results['run_at']})\n",
        f"Raw: `{json_path.relative_to(REPO_DIR)}`\n",
        "| doc | status | chunks | entities | rels | % desc | dup % | tokens | wall s | labels |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in results["documents"]:
        if "error" in r:
            lines.append(f"| {r['id']} | ERROR: {r['error'][:60]} | | | | | | | | |")
            continue
        s = r["stats"]
        top = ", ".join(f"{k}:{v}" for k, v in list(s["nodes_per_label"].items())[:5])
        lines.append(
            f"| {r['id']} | {s.get('status')} | {s.get('chunks')} | {s.get('entities')} | {s.get('relationships')} "
            f"| {s.get('pct_with_description')} | {s.get('duplicate_rate_pct')} | {s.get('token_usage')} "
            f"| {r['wall_time_s']} | {top} |")
    with open(BASELINE_MD, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", default=os.getenv("BACKEND_URL", "http://localhost:8000"))
    ap.add_argument("--model", required=True, help="model key as the frontend sends it, e.g. openai_gpt_6_luna")
    ap.add_argument("--engine", default="langchain", help="label only; which extraction engine the backend runs")
    ap.add_argument("--only", nargs="*", help="document ids from the manifest to run (default: all)")
    ap.add_argument("--keep", action="store_true", help="do not delete documents after measuring")
    ap.add_argument("--no-markdown", action="store_true", help="do not append a table to docs/baseline.md")
    args = ap.parse_args()

    manifest = json.loads((GOLDEN_DIR / "manifest.json").read_text())
    creds = form_creds()
    database = creds["database"]
    driver = GraphDatabase.driver(creds["uri"], auth=(creds["userName"], os.environ["NEO4J_PASSWORD"]))
    post(args.base_url, "/connect", creds)

    results = {"engine": args.engine, "model": args.model, "base_url": args.base_url,
               "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "extract_params": manifest["extract_params"], "documents": []}
    for doc in manifest["documents"]:
        if args.only and doc["id"] not in args.only:
            continue
        print(f"[{doc['id']}] ...", flush=True)
        entry = {"id": doc["id"], "source_type": doc["source_type"]}
        file_name = None
        try:
            file_name, fields = create_source(args.base_url, creds, doc, args.model)
            t0 = time.perf_counter()
            body = post(args.base_url, "/extract", {
                **creds, **{k: str(v) for k, v in manifest["extract_params"].items()}, **fields,
                "model": args.model, "source_type": doc["source_type"]})
            entry["wall_time_s"] = round(time.perf_counter() - t0, 2)
            entry["file_name"] = file_name
            entry["extract_response"] = {k: body["data"].get(k) for k in (
                "status", "nodeCount", "relationshipCount", "entityNodeCount", "entityEntityRelCount",
                "chunkNodeCount", "total_processing_time", "token_usage")}
            entry["stats"] = collect_stats(driver, database, file_name)
            print(f"[{doc['id']}] entities={entry['stats']['entities']} rels={entry['stats']['relationships']} "
                  f"wall={entry['wall_time_s']}s", flush=True)
        except Exception as exc:  # keep going; record the failure
            entry["error"] = str(exc)
            print(f"[{doc['id']}] ERROR {exc}", file=sys.stderr, flush=True)
        finally:
            if file_name and not args.keep:
                try:
                    delete_source(args.base_url, creds, file_name, doc["source_type"])
                except Exception as exc:
                    print(f"[{doc['id']}] cleanup failed: {exc}", file=sys.stderr)
        results["documents"].append(entry)
    driver.close()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    json_path = OUT_DIR / f"golden_{args.engine}_{args.model}_{stamp}.json"
    json_path.write_text(json.dumps(results, indent=2, default=str))
    print(f"wrote {json_path}")
    if not args.no_markdown:
        append_markdown(results, args.engine, args.model, json_path)
        print(f"appended summary to {BASELINE_MD}")


if __name__ == "__main__":
    main()
