"""Graph writer for the graphrag engine (UNWIND + MERGE, no LangChain GraphDocument).

Same semantics as the langchain engine (Neo4jGraph.add_graph_documents(baseEntityLabel=True) +
merge_relationship_between_chunk_and_entites), so the UI, post-processing, communities and every
chat mode work unchanged:

  (:__Entity__:<Label> {id, description, ...})      MERGE on id; labels added; properties merged
  (a)-[:<TYPE> {...}]->(b)                          apoc.merge.relationship
  (:Chunk {id})-[:HAS_ENTITY]->(entity)             for every chunk combined into the LLM call

Labels and relationship types are passed as parameters (dynamic labels / APOC), never
interpolated into the Cypher text, so LLM output cannot inject Cypher.
"""
import logging
import threading

from src.extraction.extractor import ExtractionResult
from src.shared.common_fn import execute_graph_query

ENTITY_CONSTRAINT = "CREATE CONSTRAINT IF NOT EXISTS FOR (e:`__Entity__`) REQUIRE e.id IS UNIQUE"

NODES_QUERY = """
UNWIND $rows AS row
MERGE (e:`__Entity__` {id: row.id})
SET e += row.properties
SET e:$(row.label)
"""

RELS_QUERY = """
UNWIND $rows AS row
MATCH (s:`__Entity__` {id: row.source})
MATCH (t:`__Entity__` {id: row.target})
CALL apoc.merge.relationship(s, row.type, {}, row.properties, t) YIELD rel
RETURN count(rel) AS n
"""

HAS_ENTITY_QUERY = """
UNWIND $rows AS row
MATCH (c:Chunk {id: row.chunk_id})
MATCH (e:`__Entity__` {id: row.entity_id})
MERGE (c)-[:HAS_ENTITY]->(e)
"""


def build_rows(result: ExtractionResult) -> tuple[list[dict], list[dict], list[dict]]:
    nodes: dict[tuple[str, str], dict] = {}
    rels: dict[tuple[str, str, str], dict] = {}
    links: set[tuple[str, str]] = set()
    for cg in result.chunk_graphs:
        for e in cg.entities:
            row = nodes.setdefault((e.id, e.label), {"id": e.id, "label": e.label, "properties": {}})
            row["properties"].update(e.properties)  # later chunks win, as with the langchain writer
            for chunk_id in cg.chunk_ids:
                links.add((chunk_id, e.id))
        for r in cg.relations:
            row = rels.setdefault((r.source, r.type, r.target),
                                  {"source": r.source, "target": r.target, "type": r.type, "properties": {}})
            row["properties"].update(r.properties)
    link_rows = [{"chunk_id": c, "entity_id": e} for c, e in sorted(links)]
    return list(nodes.values()), list(rels.values()), link_rows


# (uri, database) pairs whose __Entity__ constraint this process already ensured.
_constraint_ensured: set[tuple] = set()
_constraint_lock = threading.Lock()


def _ensure_entity_constraint(graph, db_key) -> None:
    if db_key is not None and db_key in _constraint_ensured:
        return
    execute_graph_query(graph, ENTITY_CONSTRAINT)
    if db_key is not None:
        with _constraint_lock:
            _constraint_ensured.add(db_key)


def write_extraction(graph, result: ExtractionResult, db_key: tuple | None = None) -> dict:
    """Write one batch. Returns counts for logging.

    db_key: e.g. (uri, database). When given, the __Entity__ constraint is created once per
    process for that database instead of on every batch.
    """
    node_rows, rel_rows, link_rows = build_rows(result)
    if not node_rows:
        return {"nodes": 0, "relationships": 0, "has_entity": 0}
    _ensure_entity_constraint(graph, db_key)
    execute_graph_query(graph, NODES_QUERY, params={"rows": node_rows})
    if rel_rows:
        execute_graph_query(graph, RELS_QUERY, params={"rows": rel_rows})
    if link_rows:
        execute_graph_query(graph, HAS_ENTITY_QUERY, params={"rows": link_rows})
    counts = {"nodes": len(node_rows), "relationships": len(rel_rows), "has_entity": len(link_rows)}
    logging.info("graphrag writer: %s", counts)
    return counts
