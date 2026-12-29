"""Security checks: prod startup check, Neo4j URI policy, read-only graph chat, removed middleware/package."""
import base64
import socket
from pathlib import Path

import pytest

from src import security
from src.security import InvalidNeo4jURI, read_only_graph, validate_neo4j_uri, validate_startup_config


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("ENV", "ALLOWED_FRONTEND_ORIGINS", "AUTH0_DOMAIN", "ALLOW_INSECURE_NEO4J", "ALLOW_PRIVATE_NEO4J"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AUTHENTICATION_REQUIRED", "False")
    security._resolves_only_to_public_ips.cache_clear()


@pytest.fixture
def prod(monkeypatch):
    monkeypatch.setenv("ENV", "PROD")


@pytest.fixture
def fake_dns(monkeypatch):
    """Resolve *.public.test to a public IP and everything else to a private one."""
    def fake_getaddrinfo(host, *args, **kwargs):
        if host == "unresolvable.test":
            raise socket.gaierror("no such host")
        import ipaddress

        try:
            ip = str(ipaddress.ip_address(host))  # IP literal resolves to itself
        except ValueError:
            ip = {"localhost": "127.0.0.1"}.get(host, "8.8.8.8" if host.endswith("public.test") else "10.0.0.5")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]

    monkeypatch.setattr(security.socket, "getaddrinfo", fake_getaddrinfo)


# --- startup check ----------------------------------------------------------------

def test_startup_dev_is_permissive(monkeypatch):
    monkeypatch.setenv("ALLOWED_FRONTEND_ORIGINS", "*")
    validate_startup_config()  # no ENV -> DEV -> no error


@pytest.mark.parametrize("origins", ["*", "", "https://app.example.com,*"])
def test_startup_prod_rejects_open_cors(prod, monkeypatch, origins):
    monkeypatch.setenv("ALLOWED_FRONTEND_ORIGINS", origins)
    monkeypatch.setenv("AUTHENTICATION_REQUIRED", "true")
    monkeypatch.setenv("AUTH0_DOMAIN", "tenant.auth0.com")
    with pytest.raises(RuntimeError, match="ALLOWED_FRONTEND_ORIGINS"):
        validate_startup_config()


def test_startup_prod_requires_auth(prod, monkeypatch):
    monkeypatch.setenv("ALLOWED_FRONTEND_ORIGINS", "https://app.example.com")
    with pytest.raises(RuntimeError, match="AUTHENTICATION_REQUIRED"):
        validate_startup_config()


def test_startup_prod_requires_auth0_domain(prod, monkeypatch):
    monkeypatch.setenv("ALLOWED_FRONTEND_ORIGINS", "https://app.example.com")
    monkeypatch.setenv("AUTHENTICATION_REQUIRED", "true")
    with pytest.raises(RuntimeError, match="AUTH0_DOMAIN"):
        validate_startup_config()


def test_startup_prod_ok(prod, monkeypatch):
    monkeypatch.setenv("ENV", "prod")  # case-insensitive
    monkeypatch.setenv("ALLOWED_FRONTEND_ORIGINS", "https://app.example.com, https://admin.example.com")
    monkeypatch.setenv("AUTHENTICATION_REQUIRED", "true")
    monkeypatch.setenv("AUTH0_DOMAIN", "tenant.auth0.com")
    validate_startup_config()


# --- Neo4j URI policy -------------------------------------------------------------

@pytest.mark.parametrize("uri", ["neo4j://localhost:7687", "bolt://127.0.0.1:7687", "neo4j+ssc://10.0.0.5",
                                 "neo4j+s://localhost", None, ""])
def test_uri_dev_allows_local_and_insecure(uri):
    validate_neo4j_uri(uri)


@pytest.mark.parametrize("uri", ["http://db.public.test", "file:///etc/passwd", "localhost:7687"])
def test_uri_rejects_unknown_scheme_everywhere(uri):
    with pytest.raises(InvalidNeo4jURI, match="scheme"):
        validate_neo4j_uri(uri)


def test_uri_rejects_missing_host():
    with pytest.raises(InvalidNeo4jURI, match="host"):
        validate_neo4j_uri("neo4j+s://")


@pytest.mark.parametrize("uri", ["neo4j://db.public.test", "bolt://db.public.test", "neo4j+ssc://db.public.test"])
def test_uri_prod_rejects_unverified_tls(prod, fake_dns, uri):
    with pytest.raises(InvalidNeo4jURI, match="verified TLS"):
        validate_neo4j_uri(uri)


@pytest.mark.parametrize("uri", ["neo4j+s://db.public.test:7687", "bolt+s://db.public.test"])
def test_uri_prod_allows_tls_public(prod, fake_dns, uri):
    validate_neo4j_uri(uri)


@pytest.mark.parametrize("uri", ["neo4j+s://internal.corp", "neo4j+s://localhost", "neo4j+s://169.254.169.254",
                                 "neo4j+s://[::1]:7687"])
def test_uri_prod_rejects_private_hosts(prod, fake_dns, uri):
    with pytest.raises(InvalidNeo4jURI, match="private or reserved"):
        validate_neo4j_uri(uri)


def test_uri_prod_unresolvable_host(prod, fake_dns):
    with pytest.raises(InvalidNeo4jURI, match="resolve"):
        validate_neo4j_uri("neo4j+s://unresolvable.test")


def test_uri_prod_relaxation_flags(prod, fake_dns, monkeypatch):
    monkeypatch.setenv("ALLOW_INSECURE_NEO4J", "true")
    validate_neo4j_uri("neo4j://db.public.test")
    with pytest.raises(InvalidNeo4jURI):
        validate_neo4j_uri("neo4j://internal.corp")
    monkeypatch.setenv("ALLOW_PRIVATE_NEO4J", "true")
    validate_neo4j_uri("neo4j://internal.corp")


def test_uri_dev_can_be_made_strict(fake_dns, monkeypatch):
    monkeypatch.setenv("ALLOW_INSECURE_NEO4J", "false")
    with pytest.raises(InvalidNeo4jURI):
        validate_neo4j_uri("neo4j://db.public.test")


def test_connect_rejected_uri_returns_failed_envelope(client, creds, prod, fake_dns, monkeypatch, score_module):
    def must_not_connect(credentials):
        raise AssertionError("must not open a connection for a rejected URI")

    monkeypatch.setattr(score_module, "create_graph_database_connection", must_not_connect)
    body = client.post("/connect", data={**creds, "uri": "neo4j://internal.corp:7687"}).json()
    assert body["status"] == "Failed"
    assert body["message"] == "Neo4j connection not allowed"
    assert "verified TLS" in body["error"]


def test_rejected_uri_gets_no_session_cookie(client, creds, prod, fake_dns):
    resp = client.post("/sources_list", data={**creds, "uri": "neo4j+s://internal.corp"})
    assert "llmgb_session" not in resp.headers.get("set-cookie", "")


# --- graph-mode chat Cypher is read-only ------------------------------------------

class _RecordingSession:
    def __init__(self, log, **kwargs):
        self.log = log
        log.append(("session", kwargs))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute_read(self, work):
        self.log.append(("execute_read",))

        class _Tx:
            def run(self, query, params):
                return [type("R", (), {"data": lambda self: {"n": 1}})()]

        return work(_Tx())


class _FakeDriver:
    _closed = False

    def __init__(self):
        self.log = []

    def session(self, **kwargs):
        return _RecordingSession(self.log, **kwargs)


class _GraphLike:
    """Minimal object with the attributes Neo4jGraph.query relies on."""

    def __init__(self):
        self._driver = _FakeDriver()
        self._database = "neo4j"
        self.timeout = None
        self.sanitize = True
        self.writes = []

    def _check_driver_state(self):
        pass

    def query(self, query, params=None, session_params=None):
        self.writes.append(query)
        return []


def test_read_only_graph_uses_read_access_mode():
    from neo4j import READ_ACCESS

    graph = _GraphLike()
    ro = read_only_graph(graph)
    assert ro.query("MATCH (n) RETURN count(n) AS n") == [{"n": 1}]
    kind, kwargs = graph._driver.log[0]
    assert kind == "session" and kwargs["default_access_mode"] == READ_ACCESS and kwargs["database"] == "neo4j"
    assert ("execute_read",) in graph._driver.log
    # The original graph (used for chat history writes) keeps its normal query().
    graph.query("CREATE (:X)")
    assert graph.writes == ["CREATE (:X)"]
    assert ro._driver is graph._driver


def test_read_only_view_never_closes_shared_driver():
    import gc

    class Closable(_GraphLike):
        def close(self):
            self._driver._closed = True

        def __del__(self):
            self.close()

    graph = Closable()
    ro = read_only_graph(graph)
    ro.close()
    del ro
    gc.collect()
    assert graph._driver._closed is False


def test_create_graph_chain_gets_read_only_graph(monkeypatch):
    import src.QA_integration as qa

    captured = {}
    monkeypatch.setattr(qa, "get_llm", lambda model: (object(), "fake-model", None))
    monkeypatch.setattr(qa.GraphCypherQAChain, "from_llm", classmethod(lambda cls, **kw: captured.update(kw) or "chain"))
    graph = _GraphLike()
    chain, _, _ = qa.create_graph_chain("openai_gpt_6_luna", graph)
    assert chain == "chain"
    assert captured["graph"] is not graph
    assert type(captured["graph"]).query is security._read_only_query
    assert isinstance(captured["graph"], _GraphLike)


# --- the backend's own NEO4J_* account is only ever used against NEO4J_URI ---------

SERVER_URI = "neo4j+s://db.example.com"


@pytest.fixture
def server_account(monkeypatch, score_module):
    monkeypatch.setenv("NEO4J_URI", SERVER_URI)
    monkeypatch.setenv("NEO4J_USERNAME", "svc")
    monkeypatch.setenv("NEO4J_PASSWORD", "server-secret")
    monkeypatch.setenv("NEO4J_DATABASE", "neo4j")
    monkeypatch.setattr(score_module, "connection_check_and_get_vector_dimensions",
                        lambda *a: {"message": "Connection Successful"})


@pytest.mark.parametrize("form, expected", [
    ({"uri": "neo4j+s://attacker.example.net"}, None),
    ({"uri": "neo4j+s://db.example.com:7688", "userName": "svc"}, None),
    ({"uri": SERVER_URI}, (SERVER_URI, "svc", "server-secret")),
    ({"uri": "bolt+s://DB.example.com:7687"}, (SERVER_URI, "svc", "server-secret")),
    ({}, (SERVER_URI, "svc", "server-secret")),
    ({"uri": "neo4j+s://other.example.org", "userName": "alice",
      "password": base64.b64encode(b"alice-pw").decode()}, ("neo4j+s://other.example.org", "alice", "alice-pw")),
])
def test_server_account_is_bound_to_server_uri(server_account, client, fake_graph, form, expected):
    body = client.post("/connect", data={**form, "database": "neo4j"}).json()
    if expected is None:
        assert body["status"] == "Failed" and body["message"] == "Neo4j connection not allowed", body
        assert fake_graph == []
    else:
        assert body["status"] == "Success", body
        (graph,) = fake_graph
        assert (graph.credentials.uri, graph.credentials.userName, graph.credentials.password) == expected


# --- removed SessionMiddleware / asyncio package ------------------------------------

def test_session_middleware_removed(score_module):
    names = [m.cls.__name__ for m in score_module.app.user_middleware]
    assert "SessionMiddleware" not in names


def test_requirements_do_not_shadow_stdlib_asyncio():
    reqs = (Path(__file__).resolve().parents[1] / "requirements.txt").read_text().splitlines()
    assert not any(line.strip().lower().startswith("asyncio") for line in reqs)


# --- server account binding, path validation, GCS, SSE auth -----------------------

def test_server_account_not_allowed_for_other_host(monkeypatch):
    from src.entities.user_credential import _with_server_credentials
    from src.security import ServerAccountNotAllowed

    monkeypatch.setenv("NEO4J_URI", "neo4j+s://server.example.com:7687")
    monkeypatch.setenv("NEO4J_USERNAME", "neo4j")
    monkeypatch.setenv("NEO4J_PASSWORD", "server-secret")

    with pytest.raises(ServerAccountNotAllowed):
        _with_server_credentials("neo4j+s://attacker.example.com:7687", "neo4j", None, "neo4j")

    uri, user, pw, db = _with_server_credentials("neo4j+s://server.example.com:7687", None, None, None)
    assert uri == "neo4j+s://server.example.com:7687"
    assert user == "neo4j"
    assert pw == "server-secret"


def test_get_graphdb_driver_refuses_server_password_for_other_host(monkeypatch):
    from src.entities.user_credential import Neo4jCredentials
    from src.graph_query import get_graphDB_driver
    from src.security import ServerAccountNotAllowed

    monkeypatch.setenv("NEO4J_URI", "neo4j+s://server.example.com:7687")
    monkeypatch.setenv("NEO4J_PASSWORD", "server-secret")

    creds = Neo4jCredentials(uri="neo4j+s://attacker.example.com:7687", userName="neo4j", password=None)
    with pytest.raises(ServerAccountNotAllowed):
        get_graphDB_driver(creds)


def test_validate_file_path_rejects_sibling_prefix(tmp_path, score_module):
    base_dir = tmp_path / "merged_files"
    base_dir.mkdir()
    sibling_dir = tmp_path / "merged_files_evil"
    sibling_dir.mkdir()
    (sibling_dir / "secret.txt").write_text("x")

    with pytest.raises(ValueError, match="Invalid file path"):
        score_module.validate_file_path(str(base_dir), "../merged_files_evil/secret.txt")


def test_delete_rejects_traversal_filename(client, creds, fake_graph, score_module):
    data = {
        **creds,
        "filenames": '["../secret.txt"]',
        "source_types": '["local file"]',
        "deleteEntities": "true",
    }
    body = client.post("/delete_document_and_entities", data=data).json()
    assert body["status"] == "Failed"


def test_gcs_requires_user_token():
    from src.document_sources.gcs_bucket import get_documents_from_gcs, get_documents_from_upload_cache
    from src.shared.llm_graph_builder_exception import LLMGraphBuilderException

    with pytest.raises(LLMGraphBuilderException, match="Google access token"):
        get_documents_from_gcs("proj", "bucket", "", "file.pdf", access_token=None)

    with pytest.raises(LLMGraphBuilderException, match="Invalid upload cache folder"):
        get_documents_from_upload_cache("proj", "bucket", "not-a-sha1", "file.pdf")


def test_sse_rejects_query_string_access_token(client, monkeypatch):
    monkeypatch.setenv("AUTHENTICATION_REQUIRED", "true")
    monkeypatch.setenv("AUTH0_DOMAIN", "tenant.auth0.com")
    resp = client.get("/update_extract_status/a.txt?access_token=should-not-work")
    assert resp.status_code == 401


def test_whitespace_password_cannot_bypass_host_or_db_check(monkeypatch):
    from src.entities.user_credential import _with_server_credentials
    from src.security import ServerAccountNotAllowed

    monkeypatch.setenv("NEO4J_URI", "neo4j+s://server.example.com:7687")
    monkeypatch.setenv("NEO4J_USERNAME", "neo4j")
    monkeypatch.setenv("NEO4J_PASSWORD", "server-secret")
    monkeypatch.setenv("NEO4J_DATABASE", "neo4j")

    with pytest.raises(ServerAccountNotAllowed):
        _with_server_credentials("bolt://attacker.example:7687", None, " ", None)

    with pytest.raises(ServerAccountNotAllowed, match="configured database"):
        _with_server_credentials("neo4j+s://server.example.com:7687", None, None, "other_db")


def test_create_graph_database_connection_rejects_empty_creds():
    from src.entities.user_credential import Neo4jCredentials
    from src.shared.common_fn import create_graph_database_connection

    with pytest.raises(ValueError, match="required"):
        create_graph_database_connection(Neo4jCredentials(uri="bolt://x:7687", userName="", password=""))


def test_read_only_graph_allows_keywords_in_literals_and_blocks_use():
    graph = _GraphLike()
    ro = read_only_graph(graph)
    assert ro.query("MATCH (d:Dataset {name: 'Iris Data Set'}) RETURN d.`set`") == [{"n": 1}]
    assert ro.query("MATCH (p:Product) WHERE p.name CONTAINS 'Use' RETURN p") == [{"n": 1}]
    with pytest.raises(ValueError, match="USE"):
        ro.query("USE other_db MATCH (n) RETURN n")


def test_wikipedia_rejects_ssrf_language():
    from src.document_sources.wikipedia import get_documents_from_wikipedia
    from src.shared.llm_graph_builder_exception import LLMGraphBuilderException

    with pytest.raises(LLMGraphBuilderException, match="Invalid Wikipedia language code"):
        get_documents_from_wikipedia("Neo4j", "169.254.169.254/latest/meta-data/?")


def test_get_user_session_id_refuses_shared_server_uri(monkeypatch):
    from src.QA_integration import get_user_session_id

    monkeypatch.setenv("NEO4J_URI", "neo4j+s://shared.example.com:7687")
    with pytest.raises(ValueError, match="verified user identity"):
        get_user_session_id(None, "neo4j+s://shared.example.com:7687")
    assert get_user_session_id("alice@example.com", "neo4j+s://shared.example.com:7687")


def test_cgnat_ip_blocked_and_db_url_normalised():
    from src.shared.common_fn import _normalise_db_url, is_public_ip

    assert is_public_ip("100.64.0.1") is False
    assert is_public_ip("8.8.8.8") is True
    assert _normalise_db_url("NEO4J+S://MYDB.example.io/") == "mydb.example.io:7687"
    assert _normalise_db_url("neo4j+s://mydb.example.io:7687") == "mydb.example.io:7687"


def test_source_extract_params_bounds_chunk_size():
    from pydantic import ValidationError
    from src.entities.source_extract_params import SourceScanExtractParams

    with pytest.raises(ValidationError):
        SourceScanExtractParams(model="m", token_chunk_size=1)


def test_unbounded_ai_endpoints_reject_oversized_input(client):
    big = "a" * 20001
    body = client.post("/populate_graph_schema", data={"input_text": big, "model": "openai_gpt_6_luna"}).json()
    assert body["status"] == "Failed"
    assert "20000" in body["message"]


