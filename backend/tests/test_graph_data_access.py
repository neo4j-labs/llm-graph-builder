"""graphDBdataAccess.verify_connectivity (used by /connect and the query retry loop)."""
from src.graphDB_dataAccess import graphDBdataAccess


class _Graph:
    _database = "mydb"

    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, []

    def query(self, query, params=None, session_params=None):
        self.calls.append((query, session_params))
        if self.error:
            raise self.error
        return self.result


def test_healthy_database():
    g = _Graph(result=[{"ok": 1}])
    assert graphDBdataAccess(g).verify_connectivity() is True
    query, session_params = g.calls[0]
    assert "verifyConnectivity" not in query  # that procedure does not exist in Neo4j
    assert session_params == {"database": "mydb"}  # checks the selected database


def test_unreachable_or_unexpected():
    assert graphDBdataAccess(_Graph(error=RuntimeError("defunct connection"))).verify_connectivity() is False
    assert graphDBdataAccess(_Graph(result=[])).verify_connectivity() is False
