"""Log-noise fixes from the first graphrag run: driver notification filter, constraint once per DB."""
import logging
from types import SimpleNamespace

import pytest

from src.extraction import writer
from src.extraction.extractor import ChunkGraph, Entity, ExtractionResult
from src.logger import Neo4jNotificationFilter


def _record(code, description, query="MATCH (n) RETURN n", level=logging.WARNING):
    printer = SimpleNamespace(notification=SimpleNamespace(gql_status=code, status_description=description),
                              query=query)
    return logging.LogRecord("neo4j.notifications", level, __file__, 1,
                             "Received notification from DBMS server: %s", (printer,), None)


@pytest.mark.parametrize("code", ["00NA0", "01N50", "01N51", "01N52"])
def test_benign_notifications_are_dropped(code):
    assert Neo4jNotificationFilter().filter(_record(code, "benign", level=logging.INFO)) is False


def test_notification_is_one_short_line_and_logged_once():
    f = Neo4jNotificationFilter()
    long_query = "MATCH docs = (d:Document)\n" + "WITH d " * 200
    first = _record("01N00", "warn: feature deprecated. CALL subquery without a variable scope clause", long_query)
    assert f.filter(first) is True
    message = first.getMessage()
    assert message.startswith("Neo4j notification 01N00: warn: feature deprecated")
    assert "\n" not in message and len(message) < 300 and message.endswith("...)")
    assert first.levelno == logging.WARNING
    repeat = _record("01N00", "warn: feature deprecated. CALL subquery without a variable scope clause", long_query)
    assert f.filter(repeat) is False  # repeated: demoted to DEBUG, which is not enabled


def test_other_records_pass_untouched():
    rec = logging.LogRecord("neo4j.notifications", logging.WARNING, __file__, 1, "plain %s", ("text",), None)
    assert Neo4jNotificationFilter().filter(rec) is True and rec.getMessage() == "plain text"


def test_filter_installed_on_driver_logger(score_module):
    assert any(isinstance(f, Neo4jNotificationFilter) for f in logging.getLogger("neo4j.notifications").filters)


def test_entity_constraint_created_once_per_database(monkeypatch):
    queries = []
    monkeypatch.setattr(writer, "execute_graph_query", lambda graph, q, params=None: queries.append(q))
    monkeypatch.setattr(writer, "_constraint_ensured", set())
    result = ExtractionResult(chunk_graphs=[ChunkGraph(chunk_ids=["c1"], entities=[Entity("Acme", "Company")])])
    for _ in range(3):
        writer.write_extraction(None, result, db_key=("neo4j+s://a", "neo4j"))
    writer.write_extraction(None, result, db_key=("neo4j+s://b", "neo4j"))
    writer.write_extraction(None, result)  # no key: always ensure
    assert sum(q == writer.ENTITY_CONSTRAINT for q in queries) == 3
    assert sum(q == writer.NODES_QUERY for q in queries) == 5
