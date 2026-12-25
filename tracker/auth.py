"""Authentication helpers: password hashing and stateless signed tokens.

Tokens are signed with the app ``SECRET_KEY`` via itsdangerous — no server-side
session table is needed. A token carries the user id and the account's token
version; raising the version in the database cancels every token issued before.
Password hashes
use werkzeug's PBKDF2 implementation. Both itsdangerous and werkzeug ship with
Flask, so no extra dependency is introduced.
"""

import hashlib
import os
import re
import secrets
from typing import Optional, Tuple

from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from werkzeug.security import generate_password_hash, check_password_hash

# 30 days — tokens are long-lived so users stay signed in across sessions.
TOKEN_MAX_AGE = 30 * 24 * 3600
_TOKEN_SALT = "tradeski-auth-v1"

RESET_MAX_AGE = 3600   # emailed password-reset links last an hour
_RESET_SALT = "tradeski-reset-v1"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Fallback secret for local development only. In production SECRET_KEY MUST be
# set; without it, tokens would not survive a process restart. Generated once
# per process so local dev works without configuration.
_DEV_SECRET = secrets.token_urlsafe(32)


def get_secret_key() -> str:
    return os.environ.get("SECRET_KEY") or _DEV_SECRET


def _serializer(salt: str = _TOKEN_SALT) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_secret_key(), salt=salt)


# ── Validation ───────────────────────────────────────────────────────────

def is_valid_email(email: str) -> bool:
    return bool(_EMAIL_RE.match((email or "").strip())) and len(email) <= 254


def password_problem(password: str) -> Optional[str]:
    """Return an error string if the password is unacceptable, else None."""
    if not password or len(password) < 8:
        return "Password must be at least 8 characters."
    if len(password) > 200:
        return "Password must be at most 200 characters."
    return None


# ── Password hashing ─────────────────────────────────────────────────────

def hash_password(password: str) -> str:
    return generate_password_hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    return check_password_hash(password_hash, password)


# ── Tokens ───────────────────────────────────────────────────────────────

def _load(token: str, salt: str, max_age: int) -> Optional[dict]:
    if not token or not isinstance(token, str):
        return None
    try:
        data = _serializer(salt).loads(token, max_age=max_age)
    except (BadSignature, SignatureExpired):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("uid"), int) else None


def generate_token(user_id: int, version: int = 0) -> str:
    return _serializer().dumps({"uid": user_id, "v": version})


def read_token(token: str, max_age: int = TOKEN_MAX_AGE) -> Optional[Tuple[int, int]]:
    """(user id, token version) from a genuine, unexpired token, else None.

    The caller must still compare the version with the account's: a cancelled
    token is genuine too. Tokens from before versions existed count as version 0.
    """
    data = _load(token, _TOKEN_SALT, max_age)
    return (data["uid"], data.get("v", 0)) if data else None


def verify_token(token: str, max_age: int = TOKEN_MAX_AGE) -> Optional[int]:
    """The user id in a genuine, unexpired token, else None. Does not check for cancellation."""
    found = read_token(token, max_age)
    return found[0] if found else None


# ── Password reset links ─────────────────────────────────────────────────

def password_stamp(password_hash: str) -> str:
    """Ties a reset link to the password it replaces, so it stops working once used."""
    return hashlib.sha256(password_hash.encode()).hexdigest()[:16]


def generate_reset_token(user_id: int, password_hash: str) -> str:
    return _serializer(_RESET_SALT).dumps({"uid": user_id, "pw": password_stamp(password_hash)})


def read_reset_token(token: str, max_age: int = RESET_MAX_AGE) -> Optional[Tuple[int, str]]:
    """(user id, password stamp) from a genuine, unexpired reset link, else None."""
    data = _load(token, _RESET_SALT, max_age)
    return (data["uid"], data.get("pw", "")) if data else None
