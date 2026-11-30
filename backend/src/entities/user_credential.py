import base64
import binascii
from pydantic import BaseModel, Field
from typing import Optional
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

    if uri:
        set_session_cookie(response, {
            "uri": uri,
            "userName": userName,
            "password": decoded_password,
            "database": database,
            "email": token_email,
        })

    return Neo4jCredentials(
        uri=uri,
        userName=userName,
        password=decoded_password,
        database=database,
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

    return Neo4jCredentials(
        uri=session.get("uri"),
        userName=session.get("userName"),
        password=session.get("password"),
        database=session.get("database"),
        email=token_email
    )
