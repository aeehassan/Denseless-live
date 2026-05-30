"""
Pydantic schemas for the AI Workspace router.
Covers: PDF viewer tabs, conversation management, and QA chat.
"""

from pydantic import BaseModel, Field
from typing import List, Optional
from datetime import datetime
from uuid import UUID


# ══════════════════════════════════════════════════════════════════════════════
# WORKSPACE CONTEXT  (page load — single fetch)
# ══════════════════════════════════════════════════════════════════════════════

class PDFTab(BaseModel):
    """State of one PDF viewer tab (original or condensed)."""
    available:  bool
    signed_url: Optional[str] = None   # None when the PDF has not been generated yet


class ConversationSummary(BaseModel):
    """Lightweight row shown in the conversation sidebar / list."""
    id:         UUID
    name:       str
    turn_count: int
    created_at: datetime
    updated_at: Optional[datetime] = None


class WorkspaceContextResponse(BaseModel):
    """Everything the workspace page needs on first load."""
    topic_id:         UUID
    topic_title:      str
    course_id:        UUID
    course_name:      str               # drives the breadcrumb
    tokens_remaining: int
    original_pdf:     PDFTab
    condensed_pdf:    PDFTab
    conversations:    List[ConversationSummary]


# ══════════════════════════════════════════════════════════════════════════════
# PDF SIGNED URL  (refresh when the 2-hour link expires)
# ══════════════════════════════════════════════════════════════════════════════

class SignedURLResponse(BaseModel):
    note_type:  str   # "original" | "condensed"
    signed_url: str
    expires_in: int   # seconds


# ══════════════════════════════════════════════════════════════════════════════
# MARK NOTES REVIEWED
# ══════════════════════════════════════════════════════════════════════════════

class MarkReviewedResponse(BaseModel):
    topic_id:       UUID
    notes_reviewed: bool
    message:        str


# ══════════════════════════════════════════════════════════════════════════════
# CONVERSATIONS
# ══════════════════════════════════════════════════════════════════════════════

class CreateConversationRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)


class ConversationResponse(BaseModel):
    id:         UUID
    topic_id:   UUID
    name:       str
    turn_count: int
    created_at: datetime


class ChatMessage(BaseModel):
    role:      str              # "human" | "assistant"
    content:   str
    timestamp: Optional[str] = None


class ConversationHistoryResponse(BaseModel):
    id:         UUID
    name:       str
    turn_count: int
    messages:   List[ChatMessage]


# ══════════════════════════════════════════════════════════════════════════════
# MESSAGING
# ══════════════════════════════════════════════════════════════════════════════

class SendMessageRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)
    # Controls which note chunks the retriever searches.
    # False → original uploaded PDF  |  True → AI-generated condensed notes
    from_condensed_notes: bool = False


class SendMessageResponse(BaseModel):
    chat_id:       UUID
    answer:        str
    input_tokens:  int
    output_tokens: int
    total_tokens:  int