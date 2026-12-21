import base64
import binascii
import os
from pydantic import BaseModel, Field
from typing import Optional, Dict
from urllib.parse import urlparse
from fastapi import Form, HTTPException, Request

# Server-side credential cache keyed by user email
# More reliable than session cookies for SSE/EventSource requests
_credentials_cache: Dict[str, dict] = {}


def _decode_password(password: Optional[str]) -> Optional[str]:
    """Decode the base64-encoded password sent by the frontend (see frontend/src/API/Index.ts, btoa())."""
    if not password:
        return password
    try:
        return base64.b64decode(password).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return password

class ServerAccountNotAllowed(ValueError):
    """A password-less request named a Neo4j host other than the server's own NEO4J_URI."""


def _host_and_port(uri: str) -> tuple[str, int]:
    parsed = urlparse(uri.strip())
    try:
        port = parsed.port or 7687
    except ValueError as exc:
        raise ServerAccountNotAllowed(f"Invalid port in Neo4j URI: {uri}") from exc
    return (parsed.hostname or "").lower(), port


def _with_server_credentials(uri: Optional[str], userName: Optional[str], password: Optional[str],
                             database: Optional[str]) -> tuple:
    """Resolve a password-less request to the backend's own NEO4J_* account.

    Without a password, Neo4jGraph, graph_query.get_graphDB_driver and communities.get_gds_driver
    authenticate with NEO4J_USERNAME / NEO4J_PASSWORD against whatever uri the request carries.
    Those credentials may only go to NEO4J_URI: any other host would receive them in the Bolt
    handshake, so a caller could point uri at a server it controls and collect them.
    Requests with their own password, and servers without NEO4J_PASSWORD, are unchanged.
    """
    server_password = os.getenv("NEO4J_PASSWORD")
    if password or not server_password:
        return uri, userName, password, database
    server_uri = os.getenv("NEO4J_URI")
    if uri and (not server_uri or _host_and_port(uri) != _host_and_port(server_uri)):
        raise ServerAccountNotAllowed(
            "A password is required to connect to a Neo4j database other than the server's own")
    if not server_uri:
        return uri, userName, password, database
    return server_uri, os.getenv("NEO4J_USERNAME"), server_password, database or os.getenv("NEO4J_DATABASE")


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

    def validate_required(self) -> None:
        """Validate that required credentials are present"""
        if not self.uri or not self.userName or not self.password:
            raise HTTPException(
                status_code=400,
                detail="Missing required credentials: uri, userName, and password are required"
            )

    class Config:
        """Pydantic configuration"""
        str_strip_whitespace = True  # Automatically strip whitespace from strings


async def get_neo4j_credentials(
    request: Request,
    uri: Optional[str] = Form(None),
    userName: Optional[str] = Form(None),
    password: Optional[str] = Form(None),
    database: Optional[str] = Form(None)
) -> Neo4jCredentials:
    """
    FastAPI dependency function to extract and validate Neo4j credentials from form data.
    Also stores credentials in server-side cache for SSE endpoints.
    
    Args:
        request: Incoming request, used to read the verified token email
        uri: Neo4j database URI
        userName: Neo4j username
        password: Neo4j password
        database: Neo4j database name (optional, defaults to neo4j)

    Returns:
        Neo4jCredentials: Validated credentials object

    Raises:
        HTTPException: If validation fails
    """
    # Extract email set by auth middleware
    token_email = getattr(request.state, "token_email", None)
    decoded_password = _decode_password(password)
    resolved_uri, resolved_user, resolved_password, resolved_database = _with_server_credentials(
        uri, userName, decoded_password, database)

    # Store credentials in server-side cache keyed by email
    # This allows SSE endpoints to retrieve credentials without relying on session cookies.
    # The cache keeps what the client sent, so the server's own password is never stored in it.
    if token_email:
        _credentials_cache[token_email] = {
            "uri": uri,
            "userName": userName,
            "password": decoded_password,
            "database": database
        }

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
    FastAPI dependency function to extract Neo4j credentials from server-side cache.
    Used for GET requests and SSE endpoints where form data is not available.
    
    Security: Credentials are retrieved from server-side cache keyed by user email (from JWT).
    This avoids session cookie issues with EventSource/SSE requests.
    
    Args:
        request: Incoming request, used to read the verified token email

    Returns:
        Neo4jCredentials: Validated credentials object

    Raises:
        HTTPException: If credentials not found in cache
    """
    # Extract email set by auth middleware
    token_email = getattr(request.state, "token_email", None)
    
    if not token_email:
        raise HTTPException(
            status_code=401,
            detail="Authentication required. No user email found in token."
        )
    
    # Get credentials from server-side cache
    cached_creds = _credentials_cache.get(token_email)
    
    if not cached_creds:
        raise HTTPException(
            status_code=401,
            detail="Neo4j credentials not found. Please connect to the database first via /connect or /upload endpoint."
        )
    
    uri, userName, password, database = _with_server_credentials(
        cached_creds.get("uri"), cached_creds.get("userName"), cached_creds.get("password"),
        cached_creds.get("database"))
    return Neo4jCredentials(uri=uri, userName=userName, password=password, database=database, email=token_email)
