"""Encrypted session cookie for the GET status endpoints (src/session.py)."""
import time
from http.cookies import SimpleCookie

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from src import session
from src.entities.user_credential import get_neo4j_credentials_from_session
from src.security import validate_startup_config
from tests.conftest import TEST_PASSWORD


@pytest.fixture(autouse=True)
def _fresh_key(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET", "unit-test-secret")
    monkeypatch.delenv("ENV", raising=False)
    session.reset_for_tests()
    yield
    session.reset_for_tests()


@pytest.fixture
def https_client(score_module):
    # Secure cookies are only sent over https, so use an https base URL.
    with TestClient(score_module.app, base_url="https://testserver") as c:
        yield c


class _StatusDataAccess:
    seen = {}

    def __init__(self, graph):
        _StatusDataAccess.seen["password"] = graph.credentials.password

    def get_current_status_document_node(self, file_name):
        keys = ["Status", "processingTime", "nodeCount", "relationshipCount", "model", "total_chunks", "fileSize",
                "processed_chunk", "fileSource", "chunkNodeCount", "chunkRelCount", "entityNodeCount",
                "entityEntityRelCount", "communityNodeCount", "communityRelCount", "token_usage", "embedding_model"]
        row = {k: 0 for k in keys}
        row["Status"] = "Completed"
        return [row]


def test_roundtrip_tamper_and_expiry(monkeypatch):
    secret_pw = "correct-horse-battery-staple-4821"
    token = session.encode_session({"uri": "neo4j+s://x", "password": secret_pw})
    assert session.decode_session(token)["password"] == secret_pw
    # Encrypted, not just encoded. (A long value: a 2-letter string can appear in base64 by chance.)
    assert secret_pw not in token and "neo4j+s://x" not in token
    assert session.decode_session(token[:-4] + "AAAA") is None
    assert session.decode_session(None) is None and session.decode_session("garbage") is None
    monkeypatch.setenv("SESSION_SECRET", "another-secret")
    session.reset_for_tests()
    assert session.decode_session(token) is None  # different key
    monkeypatch.setenv("SESSION_SECRET", "unit-test-secret")
    session.reset_for_tests()
    old = session.encode_session({"uri": "u"})
    real_time = time.time
    monkeypatch.setattr(time, "time", lambda: real_time() + session.MAX_AGE_SECONDS + 60)
    assert session.decode_session(old) is None  # expired after 12 h


def test_connect_sets_secure_httponly_cookie(https_client, creds, fake_graph, monkeypatch, score_module):
    monkeypatch.setattr(score_module, "connection_check_and_get_vector_dimensions",
                        lambda *a: {"message": "Connection Successful"})
    resp = https_client.post("/connect", data=creds)
    cookie = resp.headers["set-cookie"]
    assert cookie.startswith("llmgb_session=")
    lowered = cookie.lower()
    assert "httponly" in lowered and "secure" in lowered and "samesite=none" in lowered and "max-age=43200" in lowered
    assert TEST_PASSWORD not in cookie


def test_status_endpoint_uses_cookie_credentials(https_client, creds, fake_graph, monkeypatch, score_module):
    monkeypatch.setattr(score_module, "connection_check_and_get_vector_dimensions",
                        lambda *a: {"message": "Connection Successful"})
    monkeypatch.setattr(score_module, "graphDBdataAccess", _StatusDataAccess)
    https_client.cookies.clear()
    assert https_client.get("/document_status/a.txt").status_code == 401  # before connecting
    https_client.post("/connect", data=creds)
    resp = https_client.get("/document_status/a.txt")
    assert resp.status_code == 200
    assert resp.json()["file_name"]["status"] == "Completed"
    assert _StatusDataAccess.seen["password"] == TEST_PASSWORD  # decrypted from the cookie


def test_password_less_session_uses_server_account_without_storing_it(https_client, fake_graph, monkeypatch,
                                                                       score_module):
    monkeypatch.setenv("NEO4J_URI", "neo4j+s://db.example.com")
    monkeypatch.setenv("NEO4J_USERNAME", "svc")
    monkeypatch.setenv("NEO4J_PASSWORD", "server-secret-7f3a9c41")
    monkeypatch.setattr(score_module, "connection_check_and_get_vector_dimensions",
                        lambda *a: {"message": "Connection Successful"})
    monkeypatch.setattr(score_module, "graphDBdataAccess", _StatusDataAccess)
    https_client.cookies.clear()
    resp = https_client.post("/connect", data={"uri": "neo4j+s://db.example.com", "database": "neo4j"})
    stored = session.decode_session(SimpleCookie(resp.headers["set-cookie"])[session.COOKIE_NAME].value)
    assert stored["uri"] == "neo4j+s://db.example.com" and not stored.get("password")
    assert https_client.get("/document_status/a.txt").status_code == 200
    assert _StatusDataAccess.seen["password"] == "server-secret-7f3a9c41"


async def test_password_less_session_for_another_host_is_refused(monkeypatch):
    from src.security import InvalidNeo4jURI

    monkeypatch.setenv("NEO4J_URI", "neo4j+s://db.example.com")
    monkeypatch.setenv("NEO4J_PASSWORD", "server-secret")
    token = session.encode_session({"uri": "neo4j+s://attacker.example.net", "database": "neo4j"})
    with pytest.raises(InvalidNeo4jURI):
        await get_neo4j_credentials_from_session(_request(token))


def test_clear_session_removes_cookie(https_client, creds, fake_graph, monkeypatch, score_module):
    monkeypatch.setattr(score_module, "connection_check_and_get_vector_dimensions", lambda *a: {"message": "ok"})
    monkeypatch.setattr(score_module, "graphDBdataAccess", _StatusDataAccess)
    https_client.post("/connect", data=creds)
    resp = https_client.post("/clear_session")
    assert resp.json()["status"] == "Success"
    assert 'llmgb_session=""' in resp.headers["set-cookie"] or "max-age=0" in resp.headers["set-cookie"].lower()
    assert https_client.get("/document_status/a.txt").status_code == 401


def _request(cookie=None, token_email=None):
    headers = [(b"cookie", f"{session.COOKIE_NAME}={cookie}".encode())] if cookie else []
    req = Request({"type": "http", "headers": headers, "state": {}})
    if token_email:
        req.state.token_email = token_email
    return req


async def test_session_bound_to_logged_in_user():
    from fastapi import HTTPException

    token = session.encode_session({"uri": "neo4j+s://x", "userName": "u", "password": "p", "database": "d",
                                    "email": "alice@example.com"})
    creds = await get_neo4j_credentials_from_session(_request(token, "alice@example.com"))
    assert creds.password == "p" and creds.email == "alice@example.com"
    with pytest.raises(HTTPException) as exc:
        await get_neo4j_credentials_from_session(_request(token, "mallory@example.com"))
    assert exc.value.status_code == 401
    # login off: no token email, cookie alone is enough
    assert (await get_neo4j_credentials_from_session(_request(token))).uri == "neo4j+s://x"


def test_cookie_options_are_fixed():
    assert session._COOKIE_OPTIONS == {"httponly": True, "secure": True, "samesite": "none", "path": "/"}
    assert session.MAX_AGE_SECONDS == 43200


def test_dev_key_file_created_once(monkeypatch, tmp_path):
    monkeypatch.delenv("SESSION_SECRET", raising=False)
    key_file = tmp_path / ".session_secret"
    monkeypatch.setattr(session, "_DEV_SECRET_FILE", key_file)
    token = session.encode_session({"uri": "u"})
    assert key_file.exists() and oct(key_file.stat().st_mode & 0o777) == "0o600"
    session.reset_for_tests()
    assert session.decode_session(token) == {"uri": "u"}  # same key reused


def test_prod_requires_session_secret(monkeypatch):
    monkeypatch.setenv("ENV", "PROD")
    monkeypatch.delenv("SESSION_SECRET", raising=False)
    with pytest.raises(RuntimeError, match="SESSION_SECRET"):
        session.validate_session_config()
    monkeypatch.setenv("ALLOWED_FRONTEND_ORIGINS", "https://app.example.com")
    monkeypatch.setenv("AUTHENTICATION_REQUIRED", "true")
    monkeypatch.setenv("AUTH0_DOMAIN", "tenant.auth0.com")
    with pytest.raises(RuntimeError, match="SESSION_SECRET"):
        validate_startup_config()


def test_cors_any_origin_echoes_origin_with_credentials(client):
    resp = client.get("/health", headers={"Origin": "http://localhost:5173"})
    assert resp.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert resp.headers["access-control-allow-credentials"] == "true"
