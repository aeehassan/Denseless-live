"""
app/routers/auth.py
─────────────────────────────────────────────────────────────────────────────
Authentication (login/signup) and account management endpoints.

    POST   /auth/signup          Register new student + init learner profile
    POST   /auth/login           Authenticate, receive JWT
    GET    /auth/me              Identify user + get their learner profile data
    PATCH  /auth/me              Update name / phone / learning_pace
    DELETE /auth/account         Soft-delete account (stamps deleted_at)

All routes except signup and login require a valid Bearer token.
─────────────────────────────────────────────────────────────────────────────
"""

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import RedirectResponse

from app.database import supabase
from app.dependencies import get_current_user
from app.core.security import hash_password, verify_password, create_access_token
from app.schemas.auth import (
    SignupRequest,
    LoginRequest,
    UpdateProfileRequest,
    TokenResponse,
    UserResponse,
    LearnerProfileResponse,
)
from app.schemas.common import SuccessResponse

router = APIRouter(prefix="/auth", tags=["Authentication"])


# ─────────────────────────────────────────────────────────────────────────────
# POST /auth/signup
# ─────────────────────────────────────────────────────────────────────────────


@router.post(
    "/signup",
    response_model=SuccessResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a new student account",
)
async def signup(payload: SignupRequest):
    """
    Creates a new student account and initialises their learner profile.

    - Username must be globally unique (checked before insert).
    - Password is bcrypt-hashed before storage — plain text never persisted.
    - Learner profile is created atomically; user row is rolled back on failure.
    - Role defaults to **tester** — upgrade to paid is a separate admin action.
    """

    # 1. Guard: username uniqueness (covers soft-deleted rows too — UNIQUE constraint)
    existing = (
        supabase.table("users").select("id").eq("username", payload.username).execute()
    )
    if existing.data:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="That username is already taken. Please choose another.",
        )

    # 2. Insert user
    user_id = str(uuid.uuid4())
    user_row = {
        "id": user_id,
        "name": payload.name,
        "username": payload.username,
        "password_hash": hash_password(payload.password),
        "phone_number": payload.phone_number,
        "role": "tester",
    }

    user_result = supabase.table("users").insert(user_row).execute()
    if not user_result.data:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create user account. Please try again.",
        )

    # 3. Init learner profile (rollback user on failure) -- Delete the user if account creation fails
    profile_row = {
        "id": str(uuid.uuid4()),
        "user_id": user_id,
        "learning_pace": payload.learning_pace,
        "tokens_remaining": 1_000_000,
        "tokens_used": 0,
        "strong_topics": [],
        "weak_topics": [],
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }

    profile_result = supabase.table("learner_profiles").insert(profile_row).execute()
    if not profile_result.data:
        # Rollback — remove the user row so no orphan exists
        supabase.table("users").delete().eq("id", user_id).execute()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to initialise learner profile. Account creation rolled back.",
        )

    return SuccessResponse(
        message="Account created successfully. Please log in.",
        data={"user_id": user_id, "username": payload.username},
    )


# ─────────────────────────────────────────────────────────────────────────────
# POST /auth/login
# ─────────────────────────────────────────────────────────────────────────────


@router.post(
    "/login",
    response_model=TokenResponse,
    summary="Authenticate and receive a JWT",
)
async def login(payload: LoginRequest):
    """
    Verifies credentials and returns a signed JWT access token.

    - Soft-deleted accounts are blocked at this gate (deleted_at IS NOT NULL).
    - Both wrong username and wrong password return the same 401 to prevent
      username enumeration.
    """

    # 1. Fetch active user only
    result = (
        supabase.table("users")
        .select("id, name, username, role, password_hash")
        .eq("username", payload.username)
        .is_("deleted_at", "null")
        .execute()
    )

    if not result.data:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password.",
        )

    user = result.data[0]

    # 2. Verify password
    if not verify_password(payload.password, user["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password.",
        )

    # 3. Issue JWT
    token = create_access_token(
        data={
            "sub": user["id"],
            "username": user["username"],
            "role": user["role"],
        }
    )

    return TokenResponse(
        access_token=token,
        user_id=user["id"],
        username=user["username"],
        role=user["role"],
    )


# ─────────────────────────────────────────────────────────────────────────────
# GET /auth/me
# ─────────────────────────────────────────────────────────────────────────────


@router.get(
    "/me",
    summary="Get authenticated user's account and learner profile",
)
async def get_me(current_user: dict = Depends(get_current_user)):
    """
    Returns the authenticated student's account details and learner profile
    in a single response — avoids a second round trip from the frontend.
    """

    # Fetch user row
    user_result = (
        supabase.table("users")
        .select("id, name, username, role, phone_number, created_at")
        .eq("id", current_user["user_id"])
        .is_("deleted_at", "null")
        .execute()
    )
    if not user_result.data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found.",
        )

    # Fetch learner profile
    profile_result = (
        supabase.table("learner_profiles")
        .select("*")
        .eq("user_id", current_user["user_id"])
        .execute()
    )
    if not profile_result.data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Learner profile not found.",
        )

    return {
        "user": UserResponse(**user_result.data[0]),
        "profile": LearnerProfileResponse(**profile_result.data[0]),
    }


# ─────────────────────────────────────────────────────────────────────────────
# PATCH /auth/me
# ─────────────────────────────────────────────────────────────────────────────


@router.patch(
    "/me",
    response_model=SuccessResponse,
    summary="Update account details or learning pace",
)
async def update_me(
    payload: UpdateProfileRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Partial update for the authenticated student's account.

    Updatable fields:
    - **name** — display name
    - **phone_number** — optional contact number
    - **learning_pace** — "slow" | "average" | "fast"

    Only supplied fields are written; omitted fields are left unchanged.
    `learning_pace` is stored on `learner_profiles`, not `users`.
    """

    update_data = payload.model_dump(exclude_none=True)

    # Split fields between tables
    user_fields = {
        k: v for k, v in update_data.items() if k in ("name", "phone_number")
    }
    profile_fields = {k: v for k, v in update_data.items() if k == "learning_pace"}

    if not user_fields and not profile_fields:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="No updatable fields provided.",
        )

    # Update users table
    if user_fields:
        supabase.table("users").update(user_fields).eq(
            "id", current_user["user_id"]
        ).execute()

    # Update learner_profiles table
    if profile_fields:
        profile_fields["updated_at"] = datetime.now(timezone.utc).isoformat()
        supabase.table("learner_profiles").update(profile_fields).eq(
            "user_id", current_user["user_id"]
        ).execute()

    return SuccessResponse(message="Profile updated successfully.")


# ─────────────────────────────────────────────────────────────────────────────
# DELETE /auth/account
# ─────────────────────────────────────────────────────────────────────────────


@router.delete(
    "/account",
    response_model=SuccessResponse,
    summary="Soft-delete authenticated user's account",
)
async def delete_account(current_user: dict = Depends(get_current_user)):
    """
    Soft-deletes the authenticated student's account by stamping `deleted_at`.

    What happens after this call:
    - The `trg_archive_user` trigger fires → copies row to `users_archive`.
    - Login is immediately blocked (deleted_at IS NOT NULL).
    - **No cascade fires** — all courses, topics, notes, quizzes, chats and
      LTM memories are preserved in the database.
    - The account can be restored by clearing `deleted_at`.
    """

    result = (
        supabase.table("users")
        .update({"deleted_at": datetime.now(timezone.utc).isoformat()})
        .eq("id", current_user["user_id"])
        .execute()
    )

    if not result.data:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete account. Please try again.",
        )

    return SuccessResponse(
        message="Your account has been deleted. All your data is preserved and your "
        "account can be restored by contacting support."
    )

# ─────────────────────────────────────────────────────────────────────────────
# GET /auth/logout
# ─────────────────────────────────────────────────────────────────────────────

@router.get(
    "/logout",
    summary="Redirect user to the login page",
)
async def logout():
    """
    Provides a server-side redirect to the login page.
    
    Important: Because this application uses stateless Bearer JWTs rather than 
    server-side cookies, the backend cannot force token expiration here. 
    Your frontend MUST clear the JWT from its local storage when triggering 
    this route to ensure the user is actually logged out.
    """
    # Using 303 See Other ensures the browser cleanly navigates to the GET /login route
    return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)