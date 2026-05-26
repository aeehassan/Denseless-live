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

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from jose import JWTError

from app.core.security import decode_access_token

# ─── Bearer scheme ───────────────────────────────────────────────────────────

bearer_scheme = HTTPBearer()


# ─── Dependencies ────────────────────────────────────────────────────────────


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
) -> dict:
    """
    Decodes the Bearer JWT from the Authorization header and returns the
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
    token = credentials.credentials
    try:
        payload = decode_access_token(token)
        user_id: str = payload.get("sub")
        username: str = payload.get("username")
        role: str = payload.get("role")

        if not user_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token payload is missing required fields.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        return {"user_id": user_id, "username": username, "role": role}

    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token is invalid or has expired.",
            headers={"WWW-Authenticate": "Bearer"},
        )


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