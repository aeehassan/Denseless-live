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
──────────────────────────────────────────────────────────────────────────────
⚠ TODO before building the next chain router:
  Extract _get_llm()         → app/utils/llm.py
  Extract _write_token_history() → app/utils/token_tracking.py
  Both are currently duplicated from library.py.
──────────────────────────────────────────────────────────────────────────────
"""

import logging
from uuid import UUID
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, status

from app.database import supabase
from app.dependencies import get_current_user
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
from app.agent.rag.ingestion.embeddings import get_embedder
from app.agent.rag.ingestion.vector_store import get_vector_store
from app.agent.rag.chains.qa_chain import run_qa_chain

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/workspace", tags=["AI Workspace"])

STORAGE_BUCKET    = "materials"
SIGNED_URL_EXPIRY = 7200   # 2 hours — frontend refreshes via /pdf/{note_type}


# ─── LLM factory (duplicate of library.py — extract to app/utils/llm.py) ─────

def _get_llm():
    import os
    if os.getenv("APP_ENV", "dev") == "prod":
        from langchain_google_genai import ChatGoogleGenerativeAI
        return ChatGoogleGenerativeAI(
            model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
            google_api_key=os.getenv("GEMINI_API_KEY"),
            temperature=0.3,
        )
    from langchain_ollama import ChatOllama
    return ChatOllama(model=os.getenv("OLLAMA_MODEL", "llama3"))


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _get_topic_and_course(topic_id: str, user_id: str) -> tuple[dict, dict]:
    """Return (topic_row, course_row) or raise 404."""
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


def _get_chat(chat_id: str, topic_id: str, user_id: str) -> dict:
    """Return the full chat row or raise 404."""
    resp = (
        supabase.table("chats")
        .select("id, topic_id, user_id, name, stm_summary, stm_turn_count, messages, created_at, updated_at")
        .eq("id", chat_id)
        .eq("topic_id", topic_id)
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    if not resp.data:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return resp.data[0]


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
        logger.warning("Signed URL generation failed for path '%s': %s", storage_path, exc)
        return None


def _extract_answer(response) -> str:
    """
    Pull the plain-text answer out of whatever LangChain returns.
    Handles AIMessage, string, or dict (retrieval chain output).
    """
    if isinstance(response, str):
        return response
    if hasattr(response, "content"):
        return str(response.content)
    if isinstance(response, dict):
        for key in ("answer", "output", "content", "result"):
            if key in response:
                return str(response[key])
    return str(response)


def _write_token_history(user_id: str, chain: str, usage: dict) -> None:
    """
    Insert a token_history row and decrement learner_profiles.tokens_remaining.
    Both operations are best-effort — logged on failure, never raised to the caller.
    (Duplicate of library.py — extract to app/utils/token_tracking.py.)
    """
    input_tokens  = usage.get("input_tokens",  0)
    output_tokens = usage.get("output_tokens", 0)
    total_tokens  = usage.get("total_tokens",  input_tokens + output_tokens)

    try:
        supabase.table("token_history").insert({
            "user_id":       user_id,
            "chain":         chain,
            "input_tokens":  input_tokens,
            "output_tokens": output_tokens,
            "total_tokens":  total_tokens,
        }).execute()
    except Exception as exc:
        logger.error("token_history insert failed — user %s chain %s: %s", user_id, chain, exc)

    try:
        profile = (
            supabase.table("learner_profiles")
            .select("tokens_remaining, tokens_used")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        if profile.data:
            p = profile.data[0]
            supabase.table("learner_profiles").update({
                "tokens_remaining": max(0, (p["tokens_remaining"] or 0) - total_tokens),
                "tokens_used":      (p["tokens_used"] or 0) + total_tokens,
                "updated_at":       datetime.now(timezone.utc).isoformat(),
            }).eq("user_id", user_id).execute()
    except Exception as exc:
        logger.error("Token deduction failed — user %s: %s", user_id, exc)


# ══════════════════════════════════════════════════════════════════════════════
# WORKSPACE CONTEXT
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/{topic_id}", response_model=WorkspaceContextResponse)
def get_workspace_context(
    topic_id: UUID,
    current_user: dict = Depends(get_current_user),
):
    """
    Single call that gives the frontend everything it needs to render the
    workspace page: token balance, signed PDF URLs for both tabs, and the
    conversation list for the chat panel.
    """
    user_id = current_user["user_id"]
    topic, course = _get_topic_and_course(str(topic_id), user_id)

    # ── Token balance ─────────────────────────────────────────────────────────
    profile_resp = (
        supabase.table("learner_profiles")
        .select("tokens_remaining")
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    tokens_remaining = (
        profile_resp.data[0].get("tokens_remaining") or 0
    ) if profile_resp.data else 0

    # ── PDF tabs ──────────────────────────────────────────────────────────────
    notes_resp = (
        supabase.table("notes")
        .select("type, storage_path")
        .eq("topic_id", str(topic_id))
        .eq("user_id", user_id)
        .execute()
    )
    notes_by_type = {row["type"]: row for row in (notes_resp.data or [])}

    original_note  = notes_by_type.get("original")
    condensed_note = notes_by_type.get("condensed")

    original_pdf  = PDFTab(
        available  = original_note  is not None,
        signed_url = _make_signed_url(original_note["storage_path"])  if original_note  else None,
    )
    condensed_pdf = PDFTab(
        available  = condensed_note is not None,
        signed_url = _make_signed_url(condensed_note["storage_path"]) if condensed_note else None,
    )

    # ── Conversations ─────────────────────────────────────────────────────────
    convos_resp = (
        supabase.table("chats")
        .select("id, name, stm_turn_count, created_at, updated_at")
        .eq("topic_id", str(topic_id))
        .eq("user_id", user_id)
        .order("created_at", desc=False)
        .execute()
    )
    conversations = [
        ConversationSummary(
            id         = c["id"],
            name       = c["name"],
            turn_count = c.get("stm_turn_count") or 0,
            created_at = c["created_at"],
            updated_at = c.get("updated_at"),
        )
        for c in (convos_resp.data or [])
    ]

    # ── Ensure student_topics row exists (does NOT override notes_reviewed) ───
    # This creates the row silently if it's the student's first visit to this
    # topic's workspace. notes_reviewed stays False until they explicitly
    # call /mark-notes-reviewed.
    try:
        supabase.table("student_topics").upsert(
            {
                "user_id":    user_id,
                "topic_id":   str(topic_id),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
            on_conflict="user_id,topic_id",
        ).execute()
    except Exception as exc:
        logger.warning("student_topics upsert failed for topic %s: %s", topic_id, exc)

    return WorkspaceContextResponse(
        topic_id         = topic_id,
        topic_title      = topic["title"],
        course_id        = course["id"],
        course_name      = course["name"],
        tokens_remaining = tokens_remaining,
        original_pdf     = original_pdf,
        condensed_pdf    = condensed_pdf,
        conversations    = conversations,
    )


# ══════════════════════════════════════════════════════════════════════════════
# PDF SIGNED URL  (refresh endpoint)
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/{topic_id}/pdf/{note_type}", response_model=SignedURLResponse)
def get_pdf_url(
    topic_id:  UUID,
    note_type: str,
    current_user: dict = Depends(get_current_user),
):
    """
    Issue a fresh signed URL when the one from the workspace context has expired.
    The frontend should call this transparently when the PDF viewer returns a 403.
    """
    user_id = current_user["user_id"]

    if note_type not in ("original", "condensed"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="note_type must be 'original' or 'condensed'.",
        )

    _get_topic_and_course(str(topic_id), user_id)   # ownership guard

    note_resp = (
        supabase.table("notes")
        .select("storage_path")
        .eq("topic_id", str(topic_id))
        .eq("user_id", user_id)
        .eq("type", note_type)
        .limit(1)
        .execute()
    )
    if not note_resp.data:
        raise HTTPException(
            status_code=404,
            detail=f"No {note_type} notes found for this topic.",
        )

    url = _make_signed_url(note_resp.data[0]["storage_path"])
    if not url:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not generate a PDF link. Please try again.",
        )

    return SignedURLResponse(note_type=note_type, signed_url=url, expires_in=SIGNED_URL_EXPIRY)


# ══════════════════════════════════════════════════════════════════════════════
# MARK NOTES AS REVIEWED
# ══════════════════════════════════════════════════════════════════════════════

@router.patch("/{topic_id}/mark-notes-reviewed", response_model=MarkReviewedResponse)
def mark_notes_reviewed(
    topic_id: UUID,
    current_user: dict = Depends(get_current_user),
):
    """
    The frontend calls this when the student clicks "I've reviewed my notes"
    (or equivalent). Sets student_topics.notes_reviewed = True.

    The quiz router checks this flag as a prerequisite before issuing any quiz.
    Condensed notes must exist before this endpoint will accept the call —
    there's nothing to review if notes haven't been generated yet.
    """
    user_id = current_user["user_id"]
    _get_topic_and_course(str(topic_id), user_id)

    # Condensed notes must exist
    note_resp = (
        supabase.table("notes")
        .select("id")
        .eq("topic_id", str(topic_id))
        .eq("user_id", user_id)
        .eq("type", "condensed")
        .limit(1)
        .execute()
    )
    if not note_resp.data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Generate condensed notes before marking this topic as reviewed.",
        )

    supabase.table("student_topics").upsert(
        {
            "user_id":        user_id,
            "topic_id":       str(topic_id),
            "notes_reviewed": True,
            "updated_at":     datetime.now(timezone.utc).isoformat(),
        },
        on_conflict="user_id,topic_id",
    ).execute()

    return MarkReviewedResponse(
        topic_id       = topic_id,
        notes_reviewed = True,
        message        = "Topic marked as reviewed. You can now take your quiz.",
    )


# ══════════════════════════════════════════════════════════════════════════════
# CONVERSATIONS
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/{topic_id}/conversations", response_model=List[ConversationSummary])
def list_conversations(
    topic_id: UUID,
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["user_id"]
    _get_topic_and_course(str(topic_id), user_id)

    resp = (
        supabase.table("chats")
        .select("id, name, stm_turn_count, created_at, updated_at")
        .eq("topic_id", str(topic_id))
        .eq("user_id", user_id)
        .order("created_at", desc=False)
        .execute()
    )
    return [
        ConversationSummary(
            id         = c["id"],
            name       = c["name"],
            turn_count = c.get("stm_turn_count") or 0,
            created_at = c["created_at"],
            updated_at = c.get("updated_at"),
        )
        for c in (resp.data or [])
    ]


@router.post(
    "/{topic_id}/conversations",
    response_model=ConversationResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_conversation(
    topic_id: UUID,
    body: CreateConversationRequest,
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["user_id"]
    _get_topic_and_course(str(topic_id), user_id)

    # Duplicate name guard (scoped to user + topic)
    existing = (
        supabase.table("chats")
        .select("id")
        .eq("topic_id", str(topic_id))
        .eq("user_id", user_id)
        .eq("name", body.name.strip())
        .limit(1)
        .execute()
    )
    if existing.data:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A conversation with this name already exists for this topic.",
        )

    row = (
        supabase.table("chats")
        .insert({
            "user_id":        user_id,
            "topic_id":       str(topic_id),
            "name":           body.name.strip(),
            "messages":       [],
            "stm_turn_count": 0,
        })
        .execute()
    ).data[0]

    return ConversationResponse(
        id         = row["id"],
        topic_id   = topic_id,
        name       = row["name"],
        turn_count = 0,
        created_at = row["created_at"],
    )


@router.get(
    "/{topic_id}/conversations/{chat_id}",
    response_model=ConversationHistoryResponse,
)
def get_conversation(
    topic_id: UUID,
    chat_id:  UUID,
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["user_id"]
    _get_topic_and_course(str(topic_id), user_id)
    chat = _get_chat(str(chat_id), str(topic_id), user_id)

    messages = [
        ChatMessage(
            role      = m.get("role", "human"),
            content   = m.get("content", ""),
            timestamp = m.get("timestamp"),
        )
        for m in (chat.get("messages") or [])
    ]
    return ConversationHistoryResponse(
        id         = chat["id"],
        name       = chat["name"],
        turn_count = chat.get("stm_turn_count") or 0,
        messages   = messages,
    )


@router.delete(
    "/{topic_id}/conversations/{chat_id}",
    response_model=SuccessResponse,
)
def delete_conversation(
    topic_id: UUID,
    chat_id:  UUID,
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["user_id"]
    _get_topic_and_course(str(topic_id), user_id)
    _get_chat(str(chat_id), str(topic_id), user_id)

    supabase.table("chats").delete().eq("id", str(chat_id)).eq("user_id", user_id).execute()
    return SuccessResponse(success=True, message="Conversation deleted", data=None)


# ══════════════════════════════════════════════════════════════════════════════
# MESSAGING  — the core AI interaction
# ══════════════════════════════════════════════════════════════════════════════

@router.post(
    "/{topic_id}/conversations/{chat_id}/message",
    response_model=SendMessageResponse,
)
def send_message(
    topic_id: UUID,
    chat_id:  UUID,
    body: SendMessageRequest,
    current_user: dict = Depends(get_current_user),
):
    """
    Full send-message flow:

      1. Validate ownership of topic and conversation.
      2. Gate on token balance (402 if empty).
      3. Append the human message to chats.messages in DB.
         This must happen BEFORE the chain runs — run_qa_chain reads the
         last human message directly from the DB row.
      4. Run the QA chain. The chain:
           - Reads the last human message from chats.messages
           - Retrieves context chunks (condensed or original based on flag)
           - Queries / updates LTM memories
           - Generates the answer
           - Appends the assistant message to chats.messages
           - Updates stm_summary and stm_turn_count
      5. If the chain raises, roll back the human message so the conversation
         stays consistent.
      6. Extract the answer text and write token_history.
    """
    user_id = current_user["user_id"]
    topic, course = _get_topic_and_course(str(topic_id), user_id)
    chat          = _get_chat(str(chat_id), str(topic_id), user_id)

    # ── 1. Load learner profile ───────────────────────────────────────────────
    profile_resp = (
        supabase.table("learner_profiles")
        .select("learning_pace, tokens_remaining")
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    if not profile_resp.data:
        raise HTTPException(status_code=404, detail="Learner profile not found")
    profile = profile_resp.data[0]

    # ── 2. Token gate ─────────────────────────────────────────────────────────
    if (profile.get("tokens_remaining") or 0) <= 0:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="You have no tokens remaining. Please upgrade your plan.",
        )

    # ── 3. Append human message BEFORE calling the chain ─────────────────────
    now      = datetime.now(timezone.utc).isoformat()
    messages = list(chat.get("messages") or [])
    messages.append({"role": "human", "content": body.message, "timestamp": now})

    supabase.table("chats").update({
        "messages":   messages,
        "updated_at": now,
    }).eq("id", str(chat_id)).execute()

    # ── 4. Run the QA chain ───────────────────────────────────────────────────
    embedder = get_embedder()
    store    = get_vector_store(user_id, embedder)
    llm      = _get_llm()

    try:
        response = run_qa_chain(
            student_id           = user_id,
            chat_id              = str(chat_id),
            from_condensed_notes = body.from_condensed_notes,
            store                = store,
            llm                  = llm,
            learning_pace        = profile.get("learning_pace") or "average",
            current_topic        = topic["title"],
            course               = course["name"],
        )
    except Exception as exc:
        # ── 5. Roll back human message on chain failure ───────────────────────
        logger.error("run_qa_chain failed — user %s chat %s: %s", user_id, chat_id, exc)
        messages.pop()
        supabase.table("chats").update({
            "messages":   messages,
            "updated_at": now,
        }).eq("id", str(chat_id)).execute()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="The AI encountered an error generating a response. Please try again.",
        )

    # ── 6. Extract answer + write token history ───────────────────────────────
    answer = _extract_answer(response)
    usage  = getattr(response, "usage_metadata", None) or {}
    _write_token_history(user_id, "qa_chain", usage)

    input_tokens  = usage.get("input_tokens",  0)
    output_tokens = usage.get("output_tokens", 0)
    total_tokens  = usage.get("total_tokens",  input_tokens + output_tokens)

    return SendMessageResponse(
        chat_id       = chat_id,
        answer        = answer,
        input_tokens  = input_tokens,
        output_tokens = output_tokens,
        total_tokens  = total_tokens,
    )