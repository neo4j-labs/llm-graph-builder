"""Shared fixtures for the backend test suite.

Unit tests (default run) never touch Neo4j or an LLM: they patch the names that
``score.py`` imported, so they check routing, form parsing and the response envelope.
Integration tests (``-m neo4j``) need a live database. See tests/integration/.
"""
import base64
import os
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# score.py calls load_dotenv(override=True), which would let a developer's backend/.env
# (for example AUTHENTICATION_REQUIRED=true) override the test environment. Make dotenv a
# no-op *before* score or any src module is imported, so the suite is hermetic.
import dotenv  # noqa: E402

dotenv.load_dotenv = lambda *args, **kwargs: False

# Hermetic defaults. Integration tests read NEO4J_* from the real environment.
os.environ["AUTHENTICATION_REQUIRED"] = "False"
os.environ.setdefault("GCS_FILE_CACHE", "False")
os.environ.setdefault("TRACK_USER_USAGE", "False")
os.environ.setdefault("GCP_LOG_METRICS_ENABLED", "False")
os.environ.setdefault("LLM_MODEL_CONFIG_OPENAI_GPT_6_LUNA", "gpt-6-luna,sk-test-not-a-real-key")
os.environ.setdefault("EMBEDDING_PROVIDER", "sentence-transformer")
os.environ.setdefault("EMBEDDING_MODEL", "all-MiniLM-L6-v2")
# Session-cookie key, so tests never create backend/.session_secret.
os.environ.setdefault("SESSION_SECRET", "test-session-secret")

# Relative paths in the app (e.g. "./local_model") assume cwd == backend/.
os.chdir(BACKEND_DIR)

TEST_MODEL = "openai_gpt_6_luna"
TEST_PASSWORD = "s3cret-pw"


@pytest.fixture(scope="session")
def score_module():
    import score

    return score


@pytest.fixture(scope="session")
def client(score_module):
    from fastapi.testclient import TestClient

    with TestClient(score_module.app) as test_client:
        yield test_client


@pytest.fixture
def creds():
    """Form fields as the frontend sends them (password base64-encoded with btoa)."""
    return {
        "uri": "neo4j://localhost:7687",
        "userName": "neo4j",
        "password": base64.b64encode(TEST_PASSWORD.encode()).decode(),
        "database": "neo4j",
    }


class FakeGraph:
    """Stand-in for langchain_neo4j.Neo4jGraph. Records queries; returns empty results."""

    def __init__(self, credentials=None):
        self.credentials = credentials
        self.queries = []

    def query(self, query, params=None):
        self.queries.append((query, params))
        return []


@pytest.fixture
def fake_graph(monkeypatch, score_module):
    """Patch score.create_graph_database_connection. Returns the list of graphs created."""
    created = []

    def _factory(credentials):
        graph = FakeGraph(credentials)
        created.append(graph)
        return graph

    monkeypatch.setattr(score_module, "create_graph_database_connection", _factory)
    return created
