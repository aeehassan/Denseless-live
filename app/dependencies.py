"""
app/dependencies.py
─────────────────────────────────────────────────────────────────────────────
Reusable FastAPI dependency functions.

Usage in a route:
    from app.dependencies import get_current_user, require_paid

    @router.get("/something")
    async def my_route(current_user: dict = Depends(get_current_user)):
        user_id = current_user["user_id"]
        role    = current_user["role"]
        ...

get_current_user  → any authenticated user (tester or paid)
require_paid      → paid users only — raises 403 for testers
─────────────────────────────────────────────────────────────────────────────
"""

import os
from app.database import supabase
from fastapi import Depends, HTTPException, status, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from langchain_core.language_models import BaseChatModel
from jose import JWTError
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_ollama import ChatOllama

from app.core.security import decode_access_token, ACCESS_COOKIE_NAME

# ─── Bearer scheme ───────────────────────────────────────────────────────────

bearer_scheme = HTTPBearer()


# ─── Dependencies ────────────────────────────────────────────────────────────


def get_current_user(request: Request) -> dict:
    """
    Decodes the JWT from the HttpOnly cookie and returns the
    authenticated user's identity.

    Returns:
        {
            "user_id":  str (uuid),
            "username": str,
            "role":     "tester" | "paid"
        }

    Raises:
        401 — token missing, invalid, or expired.
    """
    token = request.cookies.get(ACCESS_COOKIE_NAME)

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated. Please log in.",
        )

    try:
        payload = decode_access_token(token)
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token is invalid or has expired.",
        )

    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token payload is missing required fields.",
        )

    # Check the account still exists and is not soft-deleted
    try:
        result = (
            supabase.table("users")
            .select("id, username, role")
            .eq("id", user_id)
            .is_("deleted_at", "null")
            .execute()
        )
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service temporarily unavailable.",
        )

    if not result.data:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Account not found or has been deleted.",
        )

    user = result.data[0]
    return {"user_id": user["id"], "username": user["username"], "role": user["role"]}


def require_paid(current_user: dict = Depends(get_current_user)) -> dict:
    """
    Extends get_current_user — additionally blocks tester-role accounts.

    Use on any route that should be gated behind a paid subscription.

    Raises:
        403 — authenticated but role is "tester".
    """
    if current_user["role"] != "paid":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This feature requires a paid account. Please upgrade to continue.",
        )
    return current_user


def get_llm() -> BaseChatModel:
    """Return the correct LLM for the current environment."""
    # When using vertex, it uses google cloud authentication by default
    # instead of the standard gemini api key. I'll forcibly auth with key
    env = os.environ.get("LLM_PROVIDER")
    if env == "gemini":
        return ChatGoogleGenerativeAI(
            model="gemini-2.5-flash-lite",
            project=os.environ.get("GCP_PROJECT_ID"),
            location=os.environ.get("GCP_LOCATION"),
            vertexai=True,
            timeout=200,  # Increase the timeout to 200 seconds to prevent premature connection drops
            max_retries=3,  # Your existing retry guardrail
        )

    return ChatOllama(model=os.environ.get("LLM_MODEL"))
