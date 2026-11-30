"""LLM-generated Cypher in graph-mode chat must not be able to write.

Runs real statements against Neo4j through the read-only graph that create_graph_chain()
hands to GraphCypherQAChain. Uses a unique label and cleans up after itself.
"""
import os
import uuid

import pytest
from neo4j.exceptions import ClientError

from src.security import read_only_graph

pytestmark = pytest.mark.neo4j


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
def label(graph):
    name = f"Phase1RO_{uuid.uuid4().hex[:8]}"
    graph.query(f"CREATE (:`{name}` {{id: 1}})")
    yield name
    graph.query(f"MATCH (n:`{name}`) DETACH DELETE n")


@pytest.mark.parametrize("statement", [
    "CREATE (:`{label}` {{id: 2}})",
    "MATCH (n:`{label}`) DETACH DELETE n",
    "MATCH (n:`{label}`) SET n.hacked = true",
    "MERGE (:`{label}` {{id: 3}})",
    "MATCH (n:`{label}`) REMOVE n:`{label}`",
])
def test_writes_are_rejected(graph, label, statement):
    ro = read_only_graph(graph)
    with pytest.raises(ClientError) as exc_info:
        ro.query(statement.format(label=label))
    assert "AccessMode" in (exc_info.value.code or "") or "read" in str(exc_info.value).lower()
    # Nothing changed
    rows = graph.query(f"MATCH (n:`{label}`) RETURN count(n) AS n, collect(n.hacked) AS hacked")
    assert rows == [{"n": 1, "hacked": []}]


def test_reads_work_and_original_graph_still_writes(graph, label):
    ro = read_only_graph(graph)
    assert ro.query(f"MATCH (n:`{label}`) RETURN n.id AS id") == [{"id": 1}]
    assert ro.query("RETURN $x AS x", {"x": 5}) == [{"x": 5}]
    graph.query(f"CREATE (:`{label}` {{id: 9}})")  # chat history writes go through the original
    assert graph.query(f"MATCH (n:`{label}`) RETURN count(n) AS n") == [{"n": 2}]
