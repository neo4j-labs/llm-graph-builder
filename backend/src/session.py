"""Encrypted session cookie for Neo4j credentials.

The status endpoints (/update_extract_status SSE, /document_status) are GET requests without a
form body, so they cannot receive credentials. Previously the credentials were kept in a
plaintext per-process dict keyed by the login email: with login off nothing matched (401), and
with several workers/instances a request often landed where the dict was empty.

Now every request that carries form credentials also sets an HttpOnly cookie holding them,
encrypted and timestamped with Fernet (AES-128-CBC + HMAC-SHA256). Nothing is kept in server
memory, so any worker or instance with the same SESSION_SECRET can read it.

Setting:
  SESSION_SECRET  key material (any string; required when ENV=PROD). In DEV, if unset, a random
                  key is created once in backend/.session_secret (gitignored).

Cookie: HttpOnly, Secure, SameSite=None (works when frontend and backend are on different sites;
browsers accept Secure cookies on https and on http://localhost), 12 h, refreshed on every request.
"""
import base64
import hashlib
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

COOKIE_NAME = "llmgb_session"
_DEV_SECRET_FILE = Path(__file__).resolve().parents[1] / ".session_secret"
_lock = threading.Lock()
_fernet: Optional[Fernet] = None


def _is_prod() -> bool:
    return (os.getenv("ENV") or "DEV").strip().upper() == "PROD"


def _load_secret() -> str:
    secret = (os.getenv("SESSION_SECRET") or "").strip()
    if secret:
        return secret
    if _is_prod():
        raise RuntimeError("SESSION_SECRET must be set when ENV=PROD")
    # DEV fallback: one key per checkout, shared by all local workers (e.g. gunicorn in compose).
    if not _DEV_SECRET_FILE.exists():
        fd = os.open(_DEV_SECRET_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(secrets.token_urlsafe(48))
        logging.warning("SESSION_SECRET not set: created a DEV key in %s", _DEV_SECRET_FILE)
    return _DEV_SECRET_FILE.read_text().strip()


def _get_fernet() -> Fernet:
    global _fernet
    if _fernet is None:
        with _lock:
            if _fernet is None:
                # Any secret string -> a valid 32-byte Fernet key.
                key = base64.urlsafe_b64encode(hashlib.sha256(_load_secret().encode()).digest())
                _fernet = Fernet(key)
    return _fernet


def reset_for_tests() -> None:
    global _fernet
    _fernet = None


MAX_AGE_SECONDS = 12 * 60 * 60
_COOKIE_OPTIONS = {"httponly": True, "secure": True, "samesite": "none", "path": "/"}


def encode_session(data: dict) -> str:
    payload = json.dumps(data, separators=(",", ":")).encode()
    return _get_fernet().encrypt(payload).decode()


def decode_session(token: Optional[str]) -> Optional[dict]:
    """The session dict, or None if the cookie is missing, tampered with or expired."""
    if not token:
        return None
    try:
        data = json.loads(_get_fernet().decrypt(token.encode(), ttl=MAX_AGE_SECONDS))
    except (InvalidToken, ValueError):
        return None
    return data if isinstance(data, dict) else None


def set_session_cookie(response, credentials: dict) -> None:
    data = {**credentials, "iat": int(time.time())}
    response.set_cookie(COOKIE_NAME, encode_session(data), max_age=MAX_AGE_SECONDS, **_COOKIE_OPTIONS)


def clear_session_cookie(response) -> None:
    response.delete_cookie(COOKIE_NAME, **_COOKIE_OPTIONS)


def validate_session_config() -> None:
    """Fail fast at startup: PROD needs SESSION_SECRET; DEV creates its key file early."""
    _get_fernet()
