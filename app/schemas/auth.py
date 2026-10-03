"""
app/schemas/auth.py
─────────────────────────────────────────────────────────────────────────────
Pydantic models for the /auth/* endpoints.
─────────────────────────────────────────────────────────────────────────────
"""

from typing import Literal, Optional
from pydantic import BaseModel, Field


# ─── Request bodies ──────────────────────────────────────────────────────────


class SignupRequest(BaseModel):
    """
    Registration payload.

    learning_pace is collected at signup because every downstream chain
    (notes, QA, eval) adjusts its output depth based on this value.
    It can be updated later from the profile screen.
    """

    id: str  # <-- Required client-generated UUID
    name: str = Field(..., min_length=1, max_length=100)
    username: str = Field(
        ...,
        min_length=3,
        max_length=50,
        pattern=r"^[a-zA-Z0-9_]+$",
        description="Letters, numbers and underscores only.",
    )
    password: str = Field(..., min_length=8, description="Minimum 8 characters.")
    phone_number: Optional[str] = Field(None, max_length=20)
    learning_pace: Literal["slow", "average", "fast"] = Field(
        ...,
        description="Controls how condensed notes and QA responses are tailored.",
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "id": "059121a1-aae4-4499-bfeb-8dc36d418746",
                "name": "Ada Lovelace",
                "username": "ada_love",
                "password": "securepass123",
                "phone_number": "+2348012345678",
                "learning_pace": "average",
            }
        }
    }


class LoginRequest(BaseModel):
    username: str = Field(..., description="Your registered username.")
    password: str = Field(..., description="Your password.")

    model_config = {
        "json_schema_extra": {
            "example": {
                "username": "ada_love",
                "password": "securepass123",
            }
        }
    }


class UpdateProfileRequest(BaseModel):
    """
    Allows partial updates to name, phone_number, and learning_pace.
    All fields optional — only supplied fields are updated.
    """

    name: Optional[str] = Field(None, min_length=1, max_length=100)
    phone_number: Optional[str] = Field(None, max_length=20)
    learning_pace: Optional[Literal["slow", "average", "fast"]] = None

    model_config = {
        "json_schema_extra": {
            "example": {
                "name": "Ada Lovelace Updated",
                "learning_pace": "fast",
            }
        }
    }


# ─── Response bodies/models ─────────────────────────────────────────────────────────


class TokenResponse(BaseModel):
    """Returned on successful login."""

    denseless_access_token: str
    token_type: str = "bearer"
    user_id: str
    username: str
    role: str

    model_config = {
        "json_schema_extra": {
            "example": {
                "denseless_access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
                "token_type": "bearer",
                "user_id": "3f7e1a2b-...",
                "username": "ada_love",
                "role": "tester",
            }
        }
    }


class UserResponse(BaseModel):
    """Returned by GET /auth/me."""

    id: str
    name: str
    username: str
    role: str
    phone_number: Optional[str]
    created_at: str

    model_config = {
        "json_schema_extra": {
            "example": {
                "id": "3f7e1a2b-...",
                "name": "Ada Lovelace",
                "username": "ada_love",
                "role": "tester",
                "phone_number": "+2348012345678",
                "created_at": "2026-05-01T10:00:00+00:00",
            }
        }
    }


class LearnerProfileResponse(BaseModel):
    """Returned alongside /auth/me or from the profile screen endpoint."""

    id: str
    user_id: str
    learning_pace: str
    tokens_remaining: int
    tokens_used: int
    strong_topics: list[str]  # uuid strings
    weak_topics: list[str]  # uuid strings
    updated_at: Optional[str]

    model_config = {
        "json_schema_extra": {
            "example": {
                "id": "9c3a...",
                "user_id": "3f7e1a2b-...",
                "learning_pace": "average",
                "tokens_remaining": 998400,
                "tokens_used": 1600,
                "strong_topics": [],
                "weak_topics": [],
                "updated_at": "2026-05-10T08:22:00+00:00",
            }
        }
    }
