"""
app/core/security.py
─────────────────────────────────────────────────────────────────────────────
Password hashing (bcrypt) and JWT creation / decoding.

JWT payload structure:
    sub      → user_id  (str uuid)
    username → username (str)
    role     → role     ("tester" | "paid")
    exp      → expiry   (datetime, auto-set)

Login process:
1. Authentication
2. Session start: create JWT and store in browser
3. Authorization: Use JWT to identify specific user upon each request
─────────────────────────────────────────────────────────────────────────────
"""

import os
import bcrypt
from datetime import datetime, timedelta, timezone
from typing import Optional

from jose import jwt

# ── Load environment variables from .env ─────────────────────────
from dotenv import load_dotenv

load_dotenv()
# ─── Config ──────────────────────────────────────────────────────────────────

SECRET_KEY: str = os.environ["JWT_SECRET_KEY"]
ALGORITHM: str = os.environ["ALGORITHM"]
ACCESS_TOKEN_EXPIRE_MINUTES: int = int(60 * 24 * 365 * 60)  # 1 year - Added 60s to result coz the value result is acc in seconds
ACCESS_COOKIE_NAME: str = "denseless_access_token"

# ─── Password helpers ────────────────────────────────────────────────────────


def hash_password(plain: str) -> str:
    """Returns a bcrypt hash of the given plain-text password."""
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    """Returns True if plain matches the stored bcrypt hash."""
    return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))


# ─── JWT helpers ─────────────────────────────────────────────────────────────


def create_access_token(
    data: dict,
    expires_delta: Optional[timedelta] = None,
) -> str:
    """
    Creates a signed JWT from the given payload dict.

    Automatically injects an `exp` claim.  If expires_delta is not
    supplied, ACCESS_TOKEN_EXPIRE_MINUTES is used.

    Args:
        data:          Dict to encode — must include "sub", "username", "role".
        expires_delta: Optional custom expiry window.

    Returns:
        Signed JWT string.
    """
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def decode_access_token(token: str) -> dict:
    """
    Decodes and verifies a JWT token.

    Raises:
        jose.JWTError: If the token is invalid, expired, or tampered with.

    Returns:
        Decoded payload dict.
    """
    return jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
