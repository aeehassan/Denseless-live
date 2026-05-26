"""
app/schemas/common.py
─────────────────────────────────────────────────────────────────────────────
Shared response envelopes used across all routers.

Every endpoint returns one of:
    SuccessResponse  — 2xx, operation worked
    ErrorDetail      — embedded in HTTPException bodies (FastAPI default)

Using a consistent envelope makes the frontend parsing trivial:
    if (response.success) { use response.data } else { show response.message }
─────────────────────────────────────────────────────────────────────────────
"""

from typing import Any, Optional
from pydantic import BaseModel


class SuccessResponse(BaseModel):
    """Standard success envelope for all non-list endpoints."""
    success: bool = True
    message: str
    data: Optional[Any] = None

    model_config = {
        "json_schema_extra": {
            "example": {
                "success": True,
                "message": "Operation completed successfully.",
                "data": None,
            }
        }
    }