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
import logging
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
logger = logging.getLogger(__name__)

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
    # 1. Guard: username uniqueness
    try:
        existing = (
            supabase.table("users")
            .select("id")
            .eq("username", payload.username)
            .execute()
        )
    except Exception as e:
        logger.error(f"Database error checking username: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service unavailable. Please try again later.",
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

    try:
        user_result = supabase.table("users").insert(user_row).execute()
        if not user_result.data:
            raise ValueError("No data returned from user insert")
    except Exception as e:
        logger.error(f"Failed to create user account: {e}")
        # --- NEW: Phantom Write Rollback ---
        # If the request timed out on the return trip, the user might actually be in the DB.
        # We attempt a blind delete using the generated user_id just to be safe.
        try:
            supabase.table("users").delete().eq("id", user_id).execute()
        except Exception as cleanup_error:
            logger.error(f"Phantom write cleanup failed for {user_id}: {cleanup_error}")
        # -----------------------------------

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create user account. Please try again.",
        )

    # 3. Init learner profile (Manual Rollback on failure)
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

    try:
        profile_result = (
            supabase.table("learner_profiles").insert(profile_row).execute()
        )
        if not profile_result.data:
            raise ValueError("No data returned from profile insert")
    except Exception as e:
        logger.error(f"Failed to initialize profile, initiating rollback: {e}")
        # Rollback — remove the user row so no orphan exists
        try:
            supabase.table("users").delete().eq("id", user_id).execute()
        except Exception as rollback_e:
            # Critical error: The rollback itself failed. This requires manual DB cleanup.
            logger.critical(
                f"ORPHAN USER CREATED: {user_id}. Rollback failed: {rollback_e}"
            )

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
    try:
        # 1. Fetch user by username (including soft-deleted accounts)
        result = (
            supabase.table("users")
            .select("id, name, username, role, password_hash, deleted_at") # Added deleted_at
            .eq("username", payload.username)
            .execute()
        )
    except Exception as e:
        logger.error(f"Database error during login: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, 
            detail="Login service temporarily unavailable."
        )

    # 2. Guard: Username doesn't exist at all
    if not result.data:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password.",
        )

    user = result.data[0]

    # 3. Guard: Account is soft-deleted
    if user.get("deleted_at") is not None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, # 404 fits "does not exist" perfectly
            detail="This account does not exist or has been deleted.",
        )

    # 4. Guard: Verify password
    if not verify_password(payload.password, user["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password.",
        )

    # 5. Issue JWT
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
    try:
        user_result = (
            supabase.table("users")
            .select("id, name, username, role, phone_number, created_at")
            .eq("id", current_user["user_id"])
            .is_("deleted_at", "null")
            .execute()
        )
        if not user_result.data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="User not found."
            )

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

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Database error fetching user profile: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to retrieve profile data.",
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
    update_data = payload.model_dump(exclude_none=True)

    user_fields = {
        k: v for k, v in update_data.items() if k in ("name", "phone_number")
    }
    profile_fields = {k: v for k, v in update_data.items() if k == "learning_pace"}

    if not user_fields and not profile_fields:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="No updatable fields provided.",
        )

    # To handle partial updates safely, we try both.
    # If users table succeeds but profile fails, we don't strictly need a full rollback
    # as these are independent non-critical fields, but we should inform the user.
    try:
        if user_fields:
            supabase.table("users").update(user_fields).eq(
                "id", current_user["user_id"]
            ).execute()

        if profile_fields:
            profile_fields["updated_at"] = datetime.now(timezone.utc).isoformat()
            supabase.table("learner_profiles").update(profile_fields).eq(
                "user_id", current_user["user_id"]
            ).execute()

    except Exception as e:
        logger.error(f"Error updating profile for {current_user['user_id']}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update some profile details due to a network error. Please try again.",
        )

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
    try:
        result = (
            supabase.table("users")
            .update({"deleted_at": datetime.now(timezone.utc).isoformat()})
            .eq("id", current_user["user_id"])
            .execute()
        )
        if not result.data:
            raise ValueError("No data returned during soft delete")
    except Exception as e:
        logger.error(f"Failed to delete account for {current_user['user_id']}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete account. Please try again.",
        )

    return SuccessResponse(
        message="Your account has been deleted. All your data is preserved and your account can be restored by contacting support."
    )


# ─────────────────────────────────────────────────────────────────────────────
# GET /auth/logout
# ─────────────────────────────────────────────────────────────────────────────


@router.post(
    "/logout",
    response_model=SuccessResponse,
    summary="Handle user logout",
)
async def logout():
    return SuccessResponse(
        message="Logout successful. Proceed to redirect."
    )