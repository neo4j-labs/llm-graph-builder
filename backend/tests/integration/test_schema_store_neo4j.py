"""Typed schemas against a real Neo4j: storage queries, cleanup exclusions, schema from the database.

Uses unique names/labels and removes everything it creates.
"""
import os
import uuid

import pytest

from src.graphDB_dataAccess import graphDBdataAccess
from src.schema_store import generate, store

pytestmark = pytest.mark.neo4j

SCHEMA = {
    "node_types": [{"label": "Person", "properties": [{"name": "name", "type": "STRING"},
                                                      {"name": "age", "type": "INTEGER", "required": True}]},
                   {"label": "Company"}],
    "relationship_types": [{"label": "WORKS_AT"}],
    "patterns": [{"source": "Person", "relationship": "WORKS_AT", "target": "Company"}],
}


@pytest.fixture(scope="module")
def graph():
    if not os.getenv("NEO4J_URI") or not os.getenv("NEO4J_PASSWORD"):
        pytest.skip("NEO4J_URI / NEO4J_PASSWORD not set")
    from langchain_neo4j import Neo4jGraph
    g = Neo4jGraph(url=os.environ["NEO4J_URI"], username=os.getenv("NEO4J_USERNAME", "neo4j"),
                   password=os.environ["NEO4J_PASSWORD"], database=os.getenv("NEO4J_DATABASE", "neo4j"),
                   refresh_schema=False, sanitize=True)
    yield g
    g.close()


@pytest.fixture
def name(graph):
    value = f"it-{uuid.uuid4().hex[:8]}"
    yield value
    graph.query("MATCH (s:`__Schema__` {name: $name}) DETACH DELETE s", {"name": value})


def test_versions_list_get_delete(graph, name):
    assert store.save_schema(graph, name, SCHEMA, description="first").version == 1
    assert store.save_schema(graph, name, SCHEMA, source="yaml").version == 2
    mine = [s for s in store.list_schemas(graph) if s["name"] == name]
    assert len(mine) == 1 and mine[0]["version"] == 2 and mine[0]["versions"] == [2, 1]
    latest = store.get_schema(graph, name)
    assert latest.version == 2 and latest.source == "yaml"
    assert store.get_schema(graph, name, 1).description == "first"
    assert latest.graph_schema.mandatory_property_names_for_node("Person") == {"age"}
    assert store.delete_schema(graph, name, 1) == 1
    assert store.delete_schema(graph, name) == 1
    assert not [s for s in store.list_schemas(graph) if s["name"] == name]


def test_saved_schemas_are_not_orphans_and_cannot_be_deleted_as_such(graph, name):
    store.save_schema(graph, name, SCHEMA)
    access = graphDBdataAccess(graph)
    orphans, total = access.list_unconnected_nodes()
    assert not [o for o in orphans if "__Schema__" in (o["e"].get("labels") or [])]
    element_id = graph.query("MATCH (s:`__Schema__` {name: $name}) RETURN elementId(s) AS id", {"name": name})[0]["id"]
    import json
    access.delete_unconnected_nodes(json.dumps([element_id]))
    assert store.get_schema(graph, name).version == 1  # still there


def test_schema_labels_are_hidden_from_consolidation(graph, name):
    store.save_schema(graph, name, SCHEMA)
    labels, _ = graphDBdataAccess(graph).get_nodelabels_relationships()
    assert "__Schema__" not in labels


async def test_schema_from_database_keeps_entities_and_drops_app_structure(graph):
    tag = uuid.uuid4().hex[:6]
    person, company = f"ItPerson{tag}", f"ItCompany{tag}"
    graph.query(f"""
        CREATE (d:Document {{fileName: $f, createdAt: datetime(), updatedAt: localdatetime()}})
               <-[:PART_OF]-(c:Chunk {{id: $f}})
        CREATE (c)-[:HAS_ENTITY]->(p:`__Entity__`:`{person}` {{id: 'Alice', description: 'x', age: 30,
               joined: datetime(), seen: localdatetime(), wake: time(), born: date()}})
        CREATE (c)-[:HAS_ENTITY]->(o:`__Entity__`:`{company}` {{id: 'Acme', description: 'y'}})
        CREATE (p)-[:WORKS_AT]->(o)
        CREATE (p)-[:IN_COMMUNITY]->(:`__Community__` {{id: $f, level: 0}})
    """, {"f": f"it-{tag}"})
    store.save_schema(graph, f"it-db-{tag}", SCHEMA)  # a saved schema (__Schema__) must not break the read
    try:
        schema = await generate.schema_from_database(graph)
        labels = {nt.label for nt in schema.node_types}
        assert {person, company} <= labels
        assert not labels & {"Document", "Chunk", "__Entity__", "__Schema__", "Session", "Message"}
        props = {p.name: p.type for p in schema.node_type_from_label(person).properties}
        assert props.get("age") == "INTEGER" and "id" not in props and "embedding" not in props
        # apoc names (DATE_TIME, LOCAL_DATE_TIME, TIME) are mapped to GraphSchema's
        assert (props["joined"], props["seen"], props["wake"], props["born"]) == (
            "ZONED_DATETIME", "LOCAL_DATETIME", "ZONED_TIME", "DATE")
        assert (person, "WORKS_AT", company) in {(p.source, p.relationship, p.target) for p in schema.patterns}
        assert not {rt.label for rt in schema.relationship_types} & {"PART_OF", "HAS_ENTITY"}
        assert "IN_COMMUNITY" not in {rt.label for rt in schema.relationship_types}
    finally:
        graph.query("MATCH (d:Document {fileName: $f})<-[:PART_OF]-(c:Chunk) "
                    "OPTIONAL MATCH (c)-[:HAS_ENTITY]->(e) DETACH DELETE d, c, e", {"f": f"it-{tag}"})
        graph.query("MATCH (k:`__Community__` {id: $f}) DETACH DELETE k", {"f": f"it-{tag}"})
        store.delete_schema(graph, f"it-db-{tag}")


def test_file_sample_spreads_over_chunks_and_reads_unprocessed_uploads(graph, tmp_path, monkeypatch):
    tag = uuid.uuid4().hex[:6]
    done, fresh, web = f"it-done-{tag}.pdf", f"it-new-{tag}.txt", f"it-web-{tag}"
    graph.query("""
        CREATE (d:Document {fileName: $done, fileSource: 'local file'})
        WITH d UNWIND range(0, 29) AS i CREATE (:Chunk {id: $done + i, position: i, text: 'chunk ' + i})-[:PART_OF]->(d)
    """, {"done": done})
    graph.query("CREATE (:Document {fileName: $f, fileSource: 'local file'}), (:Document {fileName: $w, fileSource: 'Web Page'})",
                {"f": fresh, "w": web})
    monkeypatch.setattr(generate, "MERGED_DIR", tmp_path)
    monkeypatch.delenv("GCS_FILE_CACHE", raising=False)
    (tmp_path / fresh).write_text("Alice works at Acme.")
    try:
        text, skipped = generate.sample_text_from_files(graph, "neo4j://x", [done, fresh, web])
        per_file = generate.SAMPLE_CHUNKS // 3
        picked = [t for t in text.split("\n\n") if t.startswith("chunk ")]
        assert len(picked) == per_file and picked[0] == "chunk 0" and picked[-1] != f"chunk {per_file - 1}"
        assert "Alice works at Acme." in text
        assert skipped and skipped[0].startswith(web)
    finally:
        graph.query("MATCH (d:Document) WHERE d.fileName IN $n OPTIONAL MATCH (d)<-[:PART_OF]-(c) DETACH DELETE d, c",
                    {"n": [done, fresh, web]})
