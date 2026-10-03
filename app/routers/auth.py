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

from fastapi import APIRouter, Depends, HTTPException, status, Request, Response

# from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from fastapi.responses import HTMLResponse, RedirectResponse
from jose import JWTError

from app.database import supabase
from app.dependencies import get_current_user
from app.core.security import (
    hash_password,
    verify_password,
    create_access_token,
    ACCESS_TOKEN_EXPIRE_MINUTES,
    ACCESS_COOKIE_NAME
)
from app.schemas.auth import (
    SignupRequest,
    LoginRequest,
    UpdateProfileRequest,
    TokenResponse,
    UserResponse,
    LearnerProfileResponse,
)
from app.core.security import decode_access_token
from app.schemas.common import SuccessResponse

# Initialize templates directly in the router
templates = Jinja2Templates(directory="templates")

router = APIRouter(prefix="/auth", tags=["Authentication"])
logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# GET & POST /auth/signup
# ─────────────────────────────────────────────────────────────────────────────


@router.get("/signup", summary="Serve the signup HTML page")
async def serve_signup_page(request: Request):
    # TO ENABLE IN FUTURE: Uncomment the lines below and delete the HTMLResponse return.

    return templates.TemplateResponse(
        request=request, name="signup.html", context={"request": request}
    )
    # return HTMLResponse(
    #     content="<h1 style='text-align: center; margin-top: 20%; font-family: sans-serif;'>Signup is unavailable at this time.</h1>",
    #     status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
    # )


@router.post(
    "/signup",
    response_model=SuccessResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a new student account",
)
async def signup(payload: SignupRequest):
    # TO ENABLE IN FUTURE: Delete the HTTPException below and uncomment the logic.

    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Signup is unavailable at this time.",
    )

    # --- COMMENTED OUT LOGIC ---
    # # 1. Use the client-provided ID (No server-side generation)
    # user_row = {
    #     "id": payload.id,
    #     "name": payload.name,
    #     "username": payload.username,
    #     "password_hash": hash_password(payload.password),
    #     "phone_number": payload.phone_number,
    #     "role": "tester",
    # }

    # try:
    #     supabase.table("users").insert(user_row).execute()

    # except Exception as e:
    #     error_msg = str(e).lower()

    #     # 2. Catch Username or ID Collision (PostgreSQL 23505)
    #     if "23505" in error_msg or "duplicate key" in error_msg:
    #         logger.info(
    #             f"Collision detected for {payload.username}. Verifying idempotency."
    #         )

    #         # Fetch the existing user to see who owns it
    #         existing = (
    #             supabase.table("users")
    #             .select("id")
    #             .eq("username", payload.username)
    #             .execute()
    #         )

    #         if not existing.data:
    #             raise HTTPException(
    #                 status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
    #                 detail="Database constraint error.",
    #             )

    #         # THE ACID CHECK: Does the existing row's ID match the payload's ID?
    #         if existing.data[0]["id"] != payload.id:
    #             # Genuine conflict: Someone else already owns this username
    #             raise HTTPException(
    #                 status_code=status.HTTP_409_CONFLICT,
    #                 detail="That username is already taken. Please choose another.",
    #             )

    #         # Idempotent match: This is our own phantom write from a network drop!
    #         # Check if this user actually finished registration (profile creation)
    #         profile_check = (
    #             supabase.table("learner_profiles")
    #             .select("id")
    #             .eq("user_id", payload.id)
    #             .execute()
    #         )

    #         if profile_check.data:
    #             # Goal State: The previous attempt fully succeeded before the connection dropped.
    #             return SuccessResponse(
    #                 message="Account already created successfully. Please log in.",
    #                 data={"user_id": payload.id, "username": payload.username},
    #             )
    #         else:
    #             # ORPHAN STATE: The previous attempt dropped before the profile was created.
    #             # Update the row with any potential changes from the retry, and proceed to step 3!
    #             supabase.table("users").update(
    #                 {
    #                     "password_hash": hash_password(payload.password),
    #                     "name": payload.name,
    #                     "phone_number": payload.phone_number,
    #                 }
    #             ).eq("id", payload.id).execute()

    #     else:
    #         logger.error(f"Failed to create user account: {e}")
    #         raise HTTPException(
    #             status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
    #             detail="Failed to create user account. Please try again.",
    #         )

    # # 3. Init learner profile (Self-Healing)
    # profile_row = {
    #     "id": payload.id,  # We can use the same payload ID for the profile, or generate a new one on the client
    #     "user_id": payload.id,
    #     "learning_pace": payload.learning_pace,
    #     "tokens_remaining": 500_000,
    #     "tokens_used": 0,
    #     "strong_topics": [],
    #     "weak_topics": [],
    #     "updated_at": datetime.now(timezone.utc).isoformat(),
    # }

    # try:
    #     supabase.table("learner_profiles").insert(profile_row).execute()
    # except Exception as e:
    #     error_msg = str(e).lower()
    #     if "23505" in error_msg or "duplicate key" in error_msg:
    #         pass  # Idempotent absorption: Profile already exists from a rapid double-click
    #     else:
    #         logger.error(f"Failed to initialize profile: {e}")
    #         raise HTTPException(
    #             status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
    #             detail="Network error during profile creation. Please click sign up again to complete registration.",
    #         )

    # return SuccessResponse(
    #     message="Account created successfully. Please log in.",
    #     data={"user_id": payload.id, "username": payload.username},
    # )


# ─────────────────────────────────────────────────────────────────────────────
# GET & POST /auth/login
# ─────────────────────────────────────────────────────────────────────────────


@router.get("/login", summary="Serve the login HTML page")
async def serve_login_page(request: Request):
    token = request.cookies.get(ACCESS_COOKIE_NAME)

    if token:
        try:
            decode_access_token(token)
            return RedirectResponse(url="/dashboard", status_code=302)
        except JWTError:
            pass  # Invalid or expired token: fall through and show the login page

    return templates.TemplateResponse(
        request=request, name="login.html", context={"request": request}
    )


@router.post(
    "/login",
    summary="Authenticate and receive an HttpOnly cookie",
)
async def login(payload: LoginRequest, response: Response):
    try:
        # 1. Fetch user by username (including soft-deleted accounts)
        result = (
            supabase.table("users")
            .select(
                "id, name, username, role, password_hash, deleted_at"
            )  # Added deleted_at
            .eq("username", payload.username)
            .execute()
        )
    except Exception as e:
        logger.error(f"Database error during login: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Login service temporarily unavailable.",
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
            status_code=status.HTTP_404_NOT_FOUND,  # 404 fits "does not exist" perfectly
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

    # 6. Set the HttpOnly Cookie
    response.set_cookie(
        key=ACCESS_COOKIE_NAME,
        value=token,
        httponly=True,
        secure=True,  # Change to True when you deploy with HTTPS
        samesite="lax",
        max_age=ACCESS_TOKEN_EXPIRE_MINUTES,  # 86400 seconds = 24 hours  # Set this to match your token expiration time in seconds
    )

    # Since the browser will handle the token automatically via the cookie,
    # no need to return the JWT in the JSON body. So, I replaced TokenResponse
    # return block with a simple dictionary.

    return {
        "message": "Login successful",
        "user_id": user["id"],
        "username": user["username"],
        "role": user["role"],
    }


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
async def logout(response: Response):
    # This instructs the browser to immediately destroy the HttpOnly cookie
    response.delete_cookie(ACCESS_COOKIE_NAME)

    return SuccessResponse(message="Logout successful. Proceed to redirect.")
