"""Startup and per-request security checks.

ENV (DEV | PROD, default DEV) mirrors the frontend's VITE_ENV. In PROD:
  * startup fails unless CORS origins are explicit and authentication is on;
  * user-supplied Neo4j URIs must use a verified-TLS scheme and resolve to public IPs,
    unless explicitly relaxed with ALLOW_INSECURE_NEO4J / ALLOW_PRIVATE_NEO4J.
Outside PROD both relaxations default to true, so local dev (neo4j://localhost) keeps working.
"""
import logging
import os
import re
import socket
import time
from functools import lru_cache
from urllib.parse import urlparse

from src.shared.common_fn import get_value_from_env, is_public_ip

SECURE_NEO4J_SCHEMES = frozenset({"neo4j+s", "bolt+s"})
# Plain-text, or TLS without certificate verification (+ssc = self-signed, open to MITM).
INSECURE_NEO4J_SCHEMES = frozenset({"neo4j", "bolt", "neo4j+ssc", "bolt+ssc"})
_DNS_CACHE_SECONDS = 300


class InvalidNeo4jURI(ValueError):
    """Raised when a user-supplied Neo4j URI is not allowed."""


class ServerAccountNotAllowed(InvalidNeo4jURI):
    """A password-less request named a Neo4j host or database other than the server's own."""


def is_prod() -> bool:
    return (os.getenv("ENV") or "DEV").strip().upper() == "PROD"


def _flag(name: str) -> bool:
    """Relaxation flags default to true outside PROD and false in PROD."""
    return bool(get_value_from_env(name, "False" if is_prod() else "True", bool))


def validate_startup_config() -> None:
    """Refuse to start a PROD backend that is open to the world. Raises RuntimeError."""
    if not is_prod():
        return
    problems = []
    origins = [o.strip() for o in (os.getenv("ALLOWED_FRONTEND_ORIGINS") or "").split(",") if o.strip()]
    if not origins or "*" in origins:
        problems.append("ALLOWED_FRONTEND_ORIGINS must list explicit origins (not empty, not '*')")
    if not get_value_from_env("AUTHENTICATION_REQUIRED", True, bool):
        problems.append("AUTHENTICATION_REQUIRED must be true")
    elif not (os.getenv("AUTH0_DOMAIN") or "").strip():
        problems.append("AUTH0_DOMAIN must be set when AUTHENTICATION_REQUIRED is true")
    if not (os.getenv("SESSION_SECRET") or "").strip():
        problems.append("SESSION_SECRET must be set (encrypts the Neo4j session cookie)")
    if problems:
        raise RuntimeError("Refusing to start with ENV=PROD: " + "; ".join(problems))


@lru_cache(maxsize=512)
def _resolves_only_to_public_ips(hostname: str, _time_bucket: int) -> bool:
    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror as exc:
        raise InvalidNeo4jURI(f"Unable to resolve Neo4j host: {hostname}") from exc
    ips = {info[4][0] for info in infos}
    return bool(ips) and all(is_public_ip(ip) for ip in ips)


def validate_neo4j_uri(uri: str | None) -> None:
    """Reject Neo4j URIs that are not allowed by the current policy. Raises InvalidNeo4jURI."""
    if not uri:
        return  # nothing to connect to; endpoints fail later exactly as before
    parsed = urlparse(uri.strip())
    scheme = (parsed.scheme or "").lower()
    if scheme not in SECURE_NEO4J_SCHEMES | INSECURE_NEO4J_SCHEMES:
        raise InvalidNeo4jURI(f"Unsupported Neo4j URI scheme '{scheme}'. Use neo4j+s:// or bolt+s://")
    if scheme in INSECURE_NEO4J_SCHEMES and not _flag("ALLOW_INSECURE_NEO4J"):
        raise InvalidNeo4jURI(
            f"Neo4j URI scheme '{scheme}://' is not allowed (no verified TLS). Use neo4j+s:// or bolt+s://")
    hostname = parsed.hostname
    if not hostname:
        raise InvalidNeo4jURI("Neo4j URI is missing a host name")
    if _flag("ALLOW_PRIVATE_NEO4J"):
        return
    if not _resolves_only_to_public_ips(hostname.lower(), int(time.time() // _DNS_CACHE_SECONDS)):
        logging.warning("Rejected Neo4j URI with non-public host: %s", hostname)
        raise InvalidNeo4jURI(f"Neo4j host '{hostname}' resolves to a private or reserved address")


_LITERALS_AND_IDENTIFIERS = re.compile(r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|`(?:``|[^`])*`")
_USE_CLAUSE = re.compile(r"\bUSE\b", re.IGNORECASE)


def _read_only_query(self, query, params=None, session_params=None):
    """Neo4jGraph.query replacement that runs every statement in a READ transaction.

    The Neo4j server rejects writes in READ access mode (Neo.ClientError.Statement.AccessMode),
    for single instances and clusters alike, so LLM-generated Cypher can't CREATE/MERGE/SET/DELETE.
    `USE` is checked outside string literals and backticked identifiers so a READ transaction
    cannot switch to another database on the same server.
    """
    stripped = _LITERALS_AND_IDENTIFIERS.sub(" ", query or "")
    if _USE_CLAUSE.search(stripped):
        raise ValueError("USE clause is not allowed in graph chat mode")
    from langchain_neo4j.graphs.neo4j_graph import _value_sanitize
    from neo4j import READ_ACCESS, unit_of_work

    self._check_driver_state()
    session_kwargs = {"database": self._database, **(session_params or {}), "default_access_mode": READ_ACCESS}

    # Managed transactions don't accept neo4j.Query objects; the timeout goes on the unit of work.
    @unit_of_work(timeout=self.timeout)
    def _work(tx):
        return [record.data() for record in tx.run(query, params or {})]

    with self._driver.session(**session_kwargs) as session:
        data = session.execute_read(_work)
    return [_value_sanitize(row) for row in data] if self.sanitize else data


@lru_cache(maxsize=None)
def _read_only_view_class(base: type) -> type:
    """Subclass of the graph's class that runs queries read-only and does NOT own the driver.

    Neo4jGraph.__del__ / close() close the driver. The view shares the original graph's driver,
    so it must never close it (dunder methods are looked up on the type, hence a subclass).
    """
    def close(self) -> None:
        pass

    def __del__(self) -> None:
        pass

    return type(f"ReadOnly{base.__name__}", (base,), {
        "query": _read_only_query, "close": close, "__del__": __del__, "__exit__": lambda self, *exc: None,
    })


def read_only_graph(graph):
    """A view of a Neo4jGraph whose query() is read-only (used for graph-mode chat Cypher).

    It shares the driver and cached schema with the original graph (which chat history keeps
    using for writes) and never closes that driver. Pass the view to GraphCypherQAChain.
    """
    view = object.__new__(_read_only_view_class(type(graph)))
    view.__dict__.update(graph.__dict__)
    return view
