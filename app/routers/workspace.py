"""
AI Workspace Router
──────────────────────────────────────────────────────────────────────────────
Endpoints
  GET    /workspace/{topic_id}
             Single page-load fetch: token balance, signed PDF URLs,
             conversation list.

  GET    /workspace/{topic_id}/pdf/{note_type}
             Refresh a signed URL when the 2-hour link expires.
             note_type: "original" | "condensed"

  PATCH  /workspace/{topic_id}/mark-notes-reviewed
             Student explicitly confirms they have read their condensed notes.
             Sets student_topics.notes_reviewed = True, which gates quiz
             access in the quiz router.

  GET    /workspace/{topic_id}/conversations
             List all conversations for this topic.

  POST   /workspace/{topic_id}/conversations
             Create a named conversation (blank, ready for messages).

  GET    /workspace/{topic_id}/conversations/{chat_id}
             Full message history for one conversation.

  DELETE /workspace/{topic_id}/conversations/{chat_id}
             Permanently delete a conversation.

  POST   /workspace/{topic_id}/conversations/{chat_id}/message
             Send a student message → receive AI answer.
             Router appends the human message BEFORE the chain runs;
             the chain appends the assistant message and updates STM.
"""

import uuid
import json
import logging
from uuid import UUID
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, status, Response, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from concurrent.futures import ThreadPoolExecutor
from postgrest.exceptions import APIError
from fastapi.templating import Jinja2Templates

from app.database import supabase
from app.dependencies import get_current_user, get_llm
from app.schemas.common import SuccessResponse
from app.schemas.workspace import (
    WorkspaceContextResponse,
    PDFTab,
    ConversationSummary,
    SignedURLResponse,
    CreateConversationRequest,
    ConversationResponse,
    ConversationHistoryResponse,
    ChatMessage,
    SendMessageRequest,
    SendMessageResponse,
    MarkReviewedResponse,
)
from app.agent.rag.ingestion.embeddings import get_embedding_model
from app.agent.rag.ingestion.vector_store import get_vector_store
from app.agent.rag.chains.qa_chain import run_qa_chain, stream_qa_chain

logger = logging.getLogger(__name__)

templates = Jinja2Templates(directory="templates")
router = APIRouter(prefix="/workspace", tags=["AI Workspace"])

STORAGE_BUCKET = "notes"
# a temporary URL that grants read-only access to a specific PDF for exactly 2 hours.
SIGNED_URL_EXPIRY = 7200  # 2 hours — frontend refreshes via /pdf/{note_type}


# ─── Helpers ──────────────────────────────────────────────────────────────────


def _get_topic_and_course(topic_id: str, user_id: str) -> tuple[dict, dict]:
    """Return (topic_row, course_row) or raise 404."""
    try:
        topic_resp = (
            supabase.table("topics")
            .select("id, title, course_id, user_id")
            .eq("id", topic_id)
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        if not topic_resp.data:
            raise HTTPException(status_code=404, detail="Topic not found")
        topic = topic_resp.data[0]

        course_resp = (
            supabase.table("courses")
            .select("id, name")
            .eq("id", topic["course_id"])
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        if not course_resp.data:
            raise HTTPException(status_code=404, detail="Course not found")

        return topic, course_resp.data[0]
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Database error verifying ownership for topic {topic_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service unavailable.",
        )


def _get_chat(chat_id: str, topic_id: str, user_id: str) -> dict:
    """Return the full active chat row or raise 404."""
    try:
        resp = (
            supabase.table("chats")
            .select(
                "id, topic_id, user_id, name, stm_summary, stm_turn_count, messages, created_at, updated_at"
            )
            .eq("id", chat_id)
            .eq("topic_id", topic_id)
            .eq("user_id", user_id)
            .eq("status", "active")  # 🛡️ GUARDRAIL ENFORCED: Pending State Pattern
            .limit(1)
            .execute()
        )
        if not resp.data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Conversation not found or still generating",
            )
        return resp.data[0]
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Database error loading chat {chat_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to retrieve conversation.",
        )


def _make_signed_url(storage_path: str) -> Optional[str]:
    """Return a signed URL from Supabase Storage, or None on failure."""
    try:
        result = supabase.storage.from_(STORAGE_BUCKET).create_signed_url(
            path=storage_path,
            expires_in=SIGNED_URL_EXPIRY,
        )
        # supabase-py returns {"signedURL": "...", "error": None}
        return result.get("signedURL") or result.get("signed_url")
    except Exception as exc:
        logger.warning(
            "Signed URL generation failed for path '%s': %s", storage_path, exc
        )
        return None


def _extract_answer(ai_response) -> str:
    """
    run_qa_chain can return:
      - a plain dict (older/alternate path), or
      - a _SyntheticResponse object, whose actual answer text lives at
        `.content["answer"]` (see app.agent.rag.chains.qa_chain._SyntheticResponse).
    Normalize both to a plain string for the API response.
    """
    if isinstance(ai_response, dict):
        return ai_response.get("answer", "")
    if hasattr(ai_response, "content") and isinstance(ai_response.content, dict):
        return ai_response.content.get("answer", "")
    return str(ai_response)


def _sse_pack(event: str, data: dict) -> str:
    """Format one Server-Sent Event frame. [PHASE 1 ADDITION]"""
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _rollback_human_message(chat_id: UUID, messages: list, now: str) -> None:
    """
    Remove the just-appended human message after a failed QA run.
    [PHASE 1: extracted from send_message's old try/except so the
    streaming path can call the same rollback logic.]
    """
    messages.pop()
    try:
        supabase.table("chats").update({"messages": messages, "updated_at": now}).eq(
            "id", str(chat_id)
        ).execute()
    except Exception as rollback_exc:
        logger.critical(
            f"Failed to rollback orphaned human message in chat {chat_id}: {rollback_exc}"
        )


def _load_message_context_parallel(
    topic_id: UUID,
    chat_id: UUID,
    user_id: str,
):
    """
    Runs the three independent, read-only lookups needed at the start of
    send_message concurrently instead of one after another:
        - _get_topic_and_course  (needs only topic_id + user_id)
        - _get_chat              (needs only chat_id + topic_id + user_id)
        - learner_profiles fetch (needs only user_id)

    None of these three depend on each other's output — they're only
    combined afterward. Nothing is skipped or cached; all three still run
    in full, every request. Pure latency change, same pattern as the
    LTM + reformulation parallelization in qa_chain.py.

    Exceptions (including HTTPException, with its original status code)
    propagate exactly as before — .result() re-raises whatever the worker
    thread raised. We call .result() in the same order the original
    sequential code ran in, so if more than one lookup fails, the same
    one "wins" as it did before.

    Returns:
        (topic, course, chat, profile)
    """

    def _do_topic_and_course():
        return _get_topic_and_course(str(topic_id), user_id)

    def _do_chat():
        return _get_chat(str(chat_id), str(topic_id), user_id)

    def _do_profile():
        try:
            profile_resp = (
                supabase.table("learner_profiles")
                .select("learning_pace, tokens_remaining")
                .eq("user_id", user_id)
                .limit(1)
                .execute()
            )
            if not profile_resp.data:
                raise HTTPException(status_code=404, detail="Learner profile not found")
            return profile_resp.data[0]
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Network error verifying tokens for chat {chat_id}: {e}")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Connection issue while verifying profile.",
            )

    with ThreadPoolExecutor(max_workers=3) as executor:
        topic_course_future = executor.submit(_do_topic_and_course)
        chat_future = executor.submit(_do_chat)
        profile_future = executor.submit(_do_profile)

        topic, course = topic_course_future.result()
        chat = chat_future.result()
        profile = profile_future.result()

    return topic, course, chat, profile


# ══════════════════════════════════════════════════════════════════════════════
# WORKSPACE CONTEXT (JSON API) — renamed from GET /{topic_id} to avoid
# colliding with the new SSR page route below.
# ══════════════════════════════════════════════════════════════════════════════


@router.get("/{topic_id}/context", response_model=WorkspaceContextResponse)
def get_workspace_context(
    topic_id: UUID,
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["user_id"]
    topic, course = _get_topic_and_course(str(topic_id), user_id)

    try:
        profile_resp = (
            supabase.table("learner_profiles")
            .select("tokens_remaining")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        tokens_remaining = (
            (profile_resp.data[0].get("tokens_remaining") or 0)
            if profile_resp.data
            else 0
        )

        notes_resp = (
            supabase.table("notes")
            .select("type, storage_path")
            .eq("topic_id", str(topic_id))
            .eq("user_id", user_id)
            .eq(
                "status", "active"
            )  # 🛡️ FIXED: was missing, now matches /study's guardrail
            .execute()
        )
        notes_by_type = {row["type"]: row for row in (notes_resp.data or [])}

        convos_resp = (
            supabase.table("chats")
            .select("id, name, stm_turn_count, created_at, updated_at")
            .eq("topic_id", str(topic_id))
            .eq("user_id", user_id)
            .eq("status", "active")
            .order("created_at", desc=False)
            .execute()
        )

        conversations = [
            ConversationSummary(
                id=c["id"],
                name=c["name"],
                turn_count=c.get("stm_turn_count") or 0,
                created_at=c["created_at"],
                updated_at=c.get("updated_at"),
            )
            for c in (convos_resp.data or [])
        ]

    except Exception as e:
        logger.error(f"Error fetching workspace data for user {user_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to load workspace data due to a database connection issue. Please try again.",
        )

    original_note = notes_by_type.get("original")
    condensed_note = notes_by_type.get("condensed")

    original_pdf = PDFTab(
        available=original_note is not None,
        signed_url=_make_signed_url(original_note["storage_path"])
        if original_note
        else None,
    )
    condensed_pdf = PDFTab(
        available=condensed_note is not None,
        signed_url=_make_signed_url(condensed_note["storage_path"])
        if condensed_note
        else None,
    )

    try:
        supabase.table("student_topics").upsert(
            {
                "user_id": user_id,
                "topic_id": str(topic_id),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
            on_conflict="user_id,topic_id",
        ).execute()
    except Exception as exc:
        logger.warning(
            f"Background state update failed for student_topics (User: {user_id}, Topic: {topic_id}): {exc}"
        )

    return WorkspaceContextResponse(
        topic_id=topic_id,
        topic_title=topic["title"],
        course_id=course["id"],
        course_name=course["name"],
        tokens_remaining=tokens_remaining,
        original_pdf=original_pdf,
        condensed_pdf=condensed_pdf,
        conversations=conversations,
    )


# ══════════════════════════════════════════════════════════════════════════════
# WORKSPACE PAGE (SSR) — this is the actual /workspace/{topic_id} target that
# /study's workspace_url redirects the browser to.
# ══════════════════════════════════════════════════════════════════════════════
def _load_study_tabs_data(topic_id: UUID, user_id: str) -> dict:
    """
    Fetches what the workspace page needs: topic/course, active notes,
    and the student's token balance for the header badge.
    """
    topic, course = _get_topic_and_course(str(topic_id), user_id)

    try:
        notes_resp = (
            supabase.table("notes")
            .select("type, storage_path")
            .eq("topic_id", str(topic_id))
            .eq("user_id", user_id)
            .eq("status", "active")
            .execute()
        )

        profile_resp = (
            supabase.table("learner_profiles")
            .select("tokens_remaining")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        tokens_remaining = (
            (profile_resp.data[0].get("tokens_remaining") or 0)
            if profile_resp.data
            else 0
        )

    except Exception as e:
        logger.error(
            f"Error fetching notes/profile for workspace page (topic {topic_id}): {e}"
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to load workspace data due to a database connection issue.",
        )

    notes_by_type = {row["type"]: row for row in (notes_resp.data or [])}
    original_note = notes_by_type.get("original")
    condensed_note = notes_by_type.get("condensed")

    return {
        "topic_title": topic["title"],
        "course_name": course["name"],
        "tokens_remaining": tokens_remaining,
        "original_pdf": PDFTab(
            available=original_note is not None,
            signed_url=_make_signed_url(original_note["storage_path"])
            if original_note
            else None,
        ),
        "condensed_pdf": PDFTab(
            available=condensed_note is not None,
            signed_url=_make_signed_url(condensed_note["storage_path"])
            if condensed_note
            else None,
        ),
    }


@router.get("", response_class=HTMLResponse)
def workspace_empty_page(
    request: Request,
    current_user: dict = Depends(get_current_user),
):
    """
    Landing page when the user reaches /workspace with no topic selected.
    Still needs the user's token balance for the header badge, even though
    there's no topic-specific data to load.
    """
    user_id = current_user["user_id"]

    try:
        profile_resp = (
            supabase.table("learner_profiles")
            .select("tokens_remaining")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        tokens_remaining = (
            (profile_resp.data[0].get("tokens_remaining") or 0)
            if profile_resp.data
            else 0
        )
    except Exception as e:
        logger.error(
            f"Error fetching token balance for empty workspace page (user {user_id}): {e}"
        )
        # Non-fatal for this page — the header badge just won't be accurate.
        # Unlike the topic page, there's no other data on this screen that
        # depends on the DB being reachable, so we don't 503 the whole page
        # over a header badge.
        tokens_remaining = 0

    return templates.TemplateResponse(
        request,
        "workspace.html",
        {
            "topic_id": None,
            "topic_title": None,
            "course_name": None,
            "tokens_remaining": tokens_remaining,
            "original_pdf": None,
            "condensed_pdf": None,
        },
    )


@router.get("/{topic_id}", response_class=HTMLResponse)
def workspace_page(
    request: Request,
    topic_id: UUID,
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["user_id"]
    data = _load_study_tabs_data(topic_id, user_id)

    return templates.TemplateResponse(
        request,
        "workspace.html",
        {
            "topic_id": topic_id,
            "topic_title": data["topic_title"],
            "course_name": data["course_name"],
            "tokens_remaining": data["tokens_remaining"],
            "original_pdf": data["original_pdf"],
            "condensed_pdf": data["condensed_pdf"],
        },
    )


# ══════════════════════════════════════════════════════════════════════════════
# PDF SIGNED URL  (refresh endpoint)
# ══════════════════════════════════════════════════════════════════════════════


@router.get("/{topic_id}/pdf/{note_type}", response_model=SignedURLResponse)
def get_pdf_url(
    topic_id: UUID,
    note_type: str,
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["user_id"]

    if note_type not in ("original", "condensed"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="note_type must be 'original' or 'condensed'.",
        )

    # 🛡️ Assumption: Verifies ownership and existence
    _get_topic_and_course(str(topic_id), user_id)

    try:
        note_resp = (
            supabase.table("notes")
            .select("storage_path")
            .eq("topic_id", str(topic_id))
            .eq("user_id", user_id)
            .eq("type", note_type)
            .eq("status", "active")  # 🛡️ GUARDRAIL ENFORCED: The Pending State Pattern
            .limit(1)
            .execute()
        )
    except Exception as e:
        logger.error(f"Error fetching note path for topic {topic_id}: {e}")
        # 🛡️ GUARDRAIL ENFORCED: Network Fault Tolerance
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to retrieve PDF link due to a database connection issue.",
        )

    if not note_resp.data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No active {note_type} notes found for this topic.",
        )

    url = _make_signed_url(note_resp.data[0]["storage_path"])
    if not url:
        raise HTTPException(
            # 502 Bad Gateway is correct here, as it implies the upstream Supabase Storage service failed
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not generate a secure PDF link from storage. Please try again.",
        )

    return SignedURLResponse(
        note_type=note_type, signed_url=url, expires_in=SIGNED_URL_EXPIRY
    )


# ══════════════════════════════════════════════════════════════════════════════
# MARK NOTES AS REVIEWED
# ══════════════════════════════════════════════════════════════════════════════


@router.patch("/{topic_id}/mark-notes-reviewed", response_model=MarkReviewedResponse)
def mark_notes_reviewed(
    topic_id: UUID,
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["user_id"]

    # 🛡️ Assumption: Verifies ownership and existence
    _get_topic_and_course(str(topic_id), user_id)

    # ── 1. Verify Active Notes Exist ──────────────────────────────────────────
    try:
        note_resp = (
            supabase.table("notes")
            .select("id")
            .eq("topic_id", str(topic_id))
            .eq("user_id", user_id)
            .eq("type", "condensed")
            .eq("status", "active")  # 🛡️ GUARDRAIL ENFORCED: Pending State Pattern
            .limit(1)
            .execute()
        )
    except Exception as e:
        logger.error(f"Error verifying notes for review: {e}")
        # 🛡️ GUARDRAIL ENFORCED: Network Fault Tolerance
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to verify notes status due to a network connection issue.",
        )

    if not note_resp.data:
        # Clarified error message so the frontend knows exactly why it failed
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You must have active, fully generated condensed notes before marking this topic as reviewed.",
        )

    # ── 2. Update Review Status (Idempotent) ──────────────────────────────────
    try:
        supabase.table("student_topics").upsert(
            {
                "user_id": user_id,
                "topic_id": str(topic_id),
                "notes_reviewed": True,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
            on_conflict="user_id,topic_id",
        ).execute()
    except Exception as e:
        logger.error(f"Failed to update notes_reviewed flag for topic {topic_id}: {e}")
        # Changed 500 to 503: Supabase execution failures from Python are almost always network/gateway drops.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to save progress due to a database sync error. Please try again.",
        )

    return MarkReviewedResponse(
        topic_id=topic_id,
        notes_reviewed=True,
        message="Topic marked as reviewed. You can now take your quiz.",
    )


# ══════════════════════════════════════════════════════════════════════════════
# CONVERSATIONS
# ══════════════════════════════════════════════════════════════════════════════


@router.get("/{topic_id}/conversations", response_model=List[ConversationSummary])
def list_conversations(topic_id: UUID, current_user: dict = Depends(get_current_user)):
    user_id = current_user["user_id"]

    # 🛡️ Assumption: Verifies ownership and existence
    _get_topic_and_course(str(topic_id), user_id)

    try:
        resp = (
            supabase.table("chats")
            .select("id, name, stm_turn_count, created_at, updated_at")
            .eq("topic_id", str(topic_id))
            .eq("user_id", user_id)
            .eq("status", "active")  # 🛡️ GUARDRAIL ENFORCED: The Pending State Pattern
            .order("created_at", desc=False)
            .execute()
        )
        return [
            ConversationSummary(
                id=c["id"],
                name=c["name"],
                turn_count=c.get("stm_turn_count") or 0,
                created_at=c["created_at"],
                updated_at=c.get("updated_at"),
            )
            for c in (resp.data or [])
        ]
    except Exception as e:
        logger.error(
            f"Failed to list conversations for user {user_id} on topic {topic_id}: {e}"
        )
        # 🛡️ GUARDRAIL ENFORCED: Network Fault Tolerance
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to retrieve chat list due to a network or database issue.",
        )


@router.post(
    "/{topic_id}/conversations",
    response_model=ConversationResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_conversation(
    topic_id: UUID,
    body: CreateConversationRequest,  # 🛡️ GUARDRAIL: body MUST contain `id: UUID`
    response: Response,  # 🛡️ Injected so we can switch 201 to 200 on retry
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["user_id"]

    # 🛡️ Assumption: Verifies ownership and existence
    _get_topic_and_course(str(topic_id), user_id)

    chat_id = str(body.id)

    # ── 1. Atomic Insert (Client-Generated UUID) ──────────────────────────────
    try:
        row = (
            supabase.table("chats")
            .insert(
                {
                    "id": chat_id,  # 🛡️ GUARDRAIL ENFORCED: Client-side ID
                    "user_id": user_id,
                    "topic_id": str(topic_id),
                    "name": body.name.strip(),
                    "messages": [],
                    "stm_turn_count": 0,
                    "status": "active",  # 🛡️ GUARDRAIL: explicitly mark as active (no AI generation in this step)
                }
            )
            .execute()
        )

        if not row.data:
            raise ValueError("No data returned during chat insertion.")

        return ConversationResponse(
            id=row.data[0]["id"],
            topic_id=topic_id,
            name=row.data[0]["name"],
            turn_count=0,
            created_at=row.data[0]["created_at"],
        )

    # ── 2. Idempotency & Collision Catch ──────────────────────────────────────
    except APIError as e:
        # 23505 is the PostgreSQL error code for unique_violation
        if e.code == "23505":
            # Check if this exact chat ID already exists and belongs to this user
            existing = (
                supabase.table("chats")
                .select("id, name, created_at")
                .eq("id", chat_id)
                .eq("user_id", user_id)
                .execute()
            )

            if existing.data:
                # 🛡️ GUARDRAIL ENFORCED: Safe Network Retry
                # The frontend lost connection and retried the exact same request.
                # We do not crash. We return the existing data and swap to 200 OK.
                logger.info(
                    f"Idempotent retry caught for chat {chat_id}. Returning 200 OK."
                )
                response.status_code = status.HTTP_200_OK

                return ConversationResponse(
                    id=existing.data[0]["id"],
                    topic_id=topic_id,
                    name=existing.data[0]["name"],
                    turn_count=0,
                    created_at=existing.data[0]["created_at"],
                )

            # If the ID wasn't the duplicate, it means the unique constraint on the NAME failed
            # (Assuming you have a UNIQUE index on topic_id + name in Supabase)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A conversation with this name already exists for this topic.",
            )

        # If it's a different database error
        logger.error(f"Database error during chat creation: {e.message}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database service unavailable. Please try again.",
        )

    except Exception as e:
        logger.error(f"Unexpected chat creation failure: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create conversation.",
        )


@router.get(
    "/{topic_id}/conversations/{chat_id}", response_model=ConversationHistoryResponse
)
def get_conversation(
    topic_id: UUID, chat_id: UUID, current_user: dict = Depends(get_current_user)
):
    user_id = current_user["user_id"]

    # These helpers now strictly enforce ownership and status=active
    _get_topic_and_course(str(topic_id), user_id)
    chat = _get_chat(str(chat_id), str(topic_id), user_id)

    # Excellent use of defensive .get() mapping
    messages = [
        ChatMessage(role=m.get("role", "human"), content=m.get("content", ""))
        for m in (chat.get("messages") or [])
    ]

    return ConversationHistoryResponse(
        id=chat["id"],
        name=chat["name"],
        turn_count=chat.get("stm_turn_count") or 0,
        messages=messages,
    )


@router.delete("/{topic_id}/conversations/{chat_id}", response_model=SuccessResponse)
def delete_conversation(
    topic_id: UUID, chat_id: UUID, current_user: dict = Depends(get_current_user)
):
    user_id = current_user["user_id"]

    # We still verify the topic exists and belongs to the user for URL integrity
    _get_topic_and_course(str(topic_id), user_id)

    # 🛡️ GUARDRAIL ENFORCED: Idempotent Deletions (Soft 404)
    # We completely remove the _get_chat() pre-check.
    # If the row doesn't exist, Supabase simply returns an empty list and does nothing.

    try:
        # Atomic, scoped delete.
        # Even if the chat_id belongs to someone else, the eq("user_id", user_id) protects it.
        supabase.table("chats").delete().eq("id", str(chat_id)).eq(
            "user_id", user_id
        ).execute()
    except Exception as e:
        logger.error(f"Failed to delete conversation {chat_id} for user {user_id}: {e}")
        # 🛡️ GUARDRAIL ENFORCED: Network Fault Tolerance
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to delete conversation due to a network issue. Please try again.",
        )

    # If the network retries this endpoint 100 times, it will safely return 200 OK 100 times.
    return SuccessResponse(
        success=True, message="Conversation deleted successfully.", data=None
    )


# ══════════════════════════════════════════════════════════════════════════════
# MESSAGING
# ══════════════════════════════════════════════════════════════════════════════


@router.post(
    "/{topic_id}/conversations/{chat_id}/message", response_model=SendMessageResponse
)
def send_message(
    topic_id: UUID,
    chat_id: UUID,
    body: SendMessageRequest,  # 🛡️ GUARDRAIL: Must now contain `message_id: UUID`
    response: Response,  # 🛡️ Injected to switch status to 200 OK on retry
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["user_id"]

    # ── 1+2. Load topic/course, chat, and learner profile — concurrently ──────
    # [PHASE 2: previously three sequential Supabase round-trips. None
    # depends on the others' output — see _load_message_context_parallel.]
    topic, course, chat, profile = _load_message_context_parallel(
        topic_id, chat_id, user_id
    )

    messages = list(chat.get("messages") or [])
    msg_id_str = str(body.message_id)

    # ── Idempotency Check (The Network Retry Guardrail) ────────────────────
    # If this exact message ID is already in the database, it's a network retry.
    # NOTE: an idempotent retry still bypasses the token gate below, exactly
    # as before — we just fetched profile earlier, we didn't move *when*
    # it gets enforced.
    for i, msg in enumerate(messages):
        if msg.get("id") == msg_id_str:
            logger.info(f"Idempotent retry caught for message {msg_id_str}.")

            # Check if the AI has already replied to this specific message
            if i + 1 < len(messages) and messages[i + 1].get("role") == "ai":
                response.status_code = status.HTTP_200_OK
                return SendMessageResponse(
                    chat_id=chat_id,
                    answer=messages[i + 1].get("content", ""),
                )
            else:
                # Edge case: The previous LLM request is still generating,
                # or it previously failed but the rollback failed too.
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="This message is currently being processed. Please wait a moment.",
                )

    # ── Token Gate ──────────────────────────────────────────────────────────
    if (profile.get("tokens_remaining") or 0) <= 0:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="You have no tokens remaining. Please upgrade your plan.",
        )

    # ── 3. Append human message ───────────────────────────────────────────────
    now = datetime.now(timezone.utc).isoformat()
    messages.append(
        {
            "id": msg_id_str,  # 🛡️ GUARDRAIL ENFORCED: Storing the client ID
            "role": "human",
            "content": body.message,
            "timestamp": now,
        }
    )

    try:
        supabase.table("chats").update(
            {
                "messages": messages,
                "updated_at": now,
            }
        ).eq("id", str(chat_id)).execute()
    except Exception as e:
        logger.error(f"Phantom update risk saving human message in chat {chat_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Network error sending message. Please check connection.",
        )

        # ── 4. Run the QA chain (streaming — PHASE 1) ─────────────────────────────
    embedder = get_embedding_model()
    store = get_vector_store(user_id, embedder)
    llm = get_llm()

    def event_stream():
        try:
            for event in stream_qa_chain(
                student_id=user_id,
                chat_id=str(chat_id),
                from_condensed_notes=body.from_condensed_notes,
                store=store,
                llm=llm,
                learning_pace=profile.get("learning_pace") or "average",
                current_topic=topic["title"],
                course=course["name"],
            ):
                if event["type"] == "delta":
                    yield _sse_pack("delta", {"text": event["text"]})
                elif event["type"] == "done":
                    yield _sse_pack(
                        "done",
                        {
                            "chat_id": str(chat_id),
                            "answer": event["content"]["answer"],
                        },
                    )
                elif event["type"] == "error":
                    logger.error(
                        "stream_qa_chain reported error — user %s chat %s: %s",
                        user_id,
                        chat_id,
                        event["message"],
                    )
                    _rollback_human_message(chat_id, messages, now)
                    yield _sse_pack(
                        "error",
                        {
                            "message": "The AI encountered an error generating a response. Please try again."
                        },
                    )
        except Exception as exc:
            logger.error(
                "stream_qa_chain crashed — user %s chat %s: %s", user_id, chat_id, exc
            )
            _rollback_human_message(chat_id, messages, now)
            yield _sse_pack(
                "error",
                {
                    "message": "The AI encountered an error generating a response. Please try again."
                },
            )

    return StreamingResponse(event_stream(), media_type="text/event-stream")
