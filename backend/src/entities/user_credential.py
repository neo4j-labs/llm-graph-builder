import base64
import binascii
import os
from pydantic import BaseModel, ConfigDict, Field
from typing import Optional
from urllib.parse import urlparse
from fastapi import Form, HTTPException, Request, Response

# Credentials for the GET status endpoints come from an encrypted HttpOnly session cookie
# (src/session.py), so they work with login off and on every worker/instance.


def _decode_password(password: Optional[str]) -> Optional[str]:
    """Decode the base64-encoded password sent by the frontend (see frontend/src/API/Index.ts, btoa())."""
    if not password:
        return password
    try:
        return base64.b64decode(password).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return password


def _normalise(value: Optional[str]) -> Optional[str]:
    return (value or "").strip() or None


def _host_and_port(uri: str) -> tuple[str, int]:
    from src.security import ServerAccountNotAllowed

    parsed = urlparse(uri.strip())
    try:
        port = parsed.port or 7687
    except ValueError as exc:
        raise ServerAccountNotAllowed(f"Invalid port in Neo4j URI: {uri}") from exc
    return (parsed.hostname or "").lower(), port


def _with_server_credentials(
    uri: Optional[str],
    userName: Optional[str],
    password: Optional[str],
    database: Optional[str],
) -> tuple:
    """Resolve a password-less request to the backend's own NEO4J_* account only for NEO4J_URI."""
    from src.security import ServerAccountNotAllowed

    uri, userName, password, database = (
        _normalise(uri),
        _normalise(userName),
        _normalise(password),
        _normalise(database),
    )
    server_password = _normalise(os.getenv("NEO4J_PASSWORD"))
    if password:
        if not uri or not userName:
            raise ServerAccountNotAllowed("uri, userName and password are all required")
        return uri, userName, password, database
    if not server_password:
        return uri, userName, password, database
    server_uri = _normalise(os.getenv("NEO4J_URI"))
    if uri and (not server_uri or _host_and_port(uri) != _host_and_port(server_uri)):
        raise ServerAccountNotAllowed(
            "A password is required to connect to a Neo4j database other than the server's own"
        )
    if not server_uri:
        return uri, userName, password, database
    server_database = _normalise(os.getenv("NEO4J_DATABASE"))
    if database and server_database and database != server_database:
        raise ServerAccountNotAllowed("The server account may only be used with the configured database")
    return server_uri, _normalise(os.getenv("NEO4J_USERNAME")), server_password, server_database or database


class Neo4jCredentials(BaseModel):
    """
    Neo4j database credentials model with validation.
    Used as a dependency for FastAPI endpoints requiring database access.
    """
    uri: Optional[str] = Field(None, description="Neo4j database URI")
    userName: Optional[str] = Field(None, description="Neo4j username")
    password: Optional[str] = Field(None, description="Neo4j password")
    database: Optional[str] = Field(None, description="Neo4j database name")
    email: Optional[str] = Field(None, description="User email for logging")

    model_config = ConfigDict(str_strip_whitespace=True)  # strip whitespace from strings


async def get_neo4j_credentials(
    request: Request,
    response: Response,
    uri: Optional[str] = Form(None),
    userName: Optional[str] = Form(None),
    password: Optional[str] = Form(None),
    database: Optional[str] = Form(None)
) -> Neo4jCredentials:
    """
    FastAPI dependency: Neo4j credentials from the form fields.

    Also refreshes the encrypted session cookie, so the GET status endpoints
    (SSE /update_extract_status, /document_status) can find the same credentials.

    Raises:
        InvalidNeo4jURI: If the URI scheme/host is not allowed (see src/security.py);
            score.py turns it into a "Failed" API response.
    """
    # Validate the user-supplied URI before storing or connecting (src/security.py).
    # Imported lazily: src.security -> src.shared.common_fn -> this module (circular at import time).
    from src.security import validate_neo4j_uri
    from src.session import set_session_cookie
    validate_neo4j_uri(uri)

    token_email = getattr(request.state, "token_email", None)
    decoded_password = _decode_password(password)
    resolved_uri, resolved_user, resolved_password, resolved_database = _with_server_credentials(
        uri, userName, decoded_password, database
    )

    # Store what the client sent so the server's own NEO4J_PASSWORD is never persisted in the cookie.
    if uri:
        set_session_cookie(response, {
            "uri": uri,
            "userName": userName,
            "password": decoded_password,
            "database": database,
            "email": token_email,
        })

    return Neo4jCredentials(
        uri=resolved_uri,
        userName=resolved_user,
        password=resolved_password,
        database=resolved_database,
        email=token_email
    )


async def get_neo4j_credentials_from_session(
    request: Request
) -> Neo4jCredentials:
    """
    FastAPI dependency for GET/SSE endpoints: Neo4j credentials from the encrypted session cookie.

    With login on, the cookie must belong to the logged-in user (same email as the token).

    Raises:
        HTTPException 401: no valid session (never connected, expired, tampered) or another user's.
    """
    from src.session import COOKIE_NAME, decode_session

    token_email = getattr(request.state, "token_email", None)
    session = decode_session(request.cookies.get(COOKIE_NAME))
    if not session or not session.get("uri"):
        raise HTTPException(
            status_code=401,
            detail="No active Neo4j session. Please connect to the database first."
        )
    if token_email and session.get("email") != token_email:
        raise HTTPException(status_code=401, detail="Session belongs to a different user. Please connect again.")

    uri, userName, password, database = _with_server_credentials(
        session.get("uri"),
        session.get("userName"),
        session.get("password"),
        session.get("database"),
    )

    return Neo4jCredentials(
        uri=uri,
        userName=userName,
        password=password,
        database=database,
        email=token_email
    )
