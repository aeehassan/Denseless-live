"""
Pydantic schemas for the Library router (Courses + Topics).
"""

from pydantic import BaseModel, Field
from typing import List, Optional
from datetime import datetime
from uuid import UUID


# ══════════════════════════════════════════════════════════════════════════════
# COURSES
# ══════════════════════════════════════════════════════════════════════════════


class CreateCourseRequest(BaseModel):
    id: str  # Allow the frontend to pass the ID
    name: str = Field(..., min_length=1, max_length=200)


class CourseResponse(BaseModel):
    id: UUID
    name: str
    created_at: datetime


class CoursesListResponse(BaseModel):
    courses: List[CourseResponse]
    total: int


# ══════════════════════════════════════════════════════════════════════════════
# TOPICS
# ══════════════════════════════════════════════════════════════════════════════


class TopicResponse(BaseModel):
    id: UUID
    course_id: UUID
    title: str
    created_at: datetime
    has_original_notes: bool = False
    has_condensed_notes: bool = False
    condensed_notes_status: Optional[str] = None
    pretest_completed: bool = False


class TopicsListResponse(BaseModel):
    course_name: str  # drives the breadcrumb: "Library > {course_name}"
    course_id: UUID
    topics: List[TopicResponse]
    total: int


class CreateTopicResponse(BaseModel):
    id: UUID
    course_id: UUID
    title: str
    note_id: UUID  # notes row created for the ingested original PDF
    chunks_added: int
    created_at: datetime
    requires_pretest: bool = False


class GenerateNotesResponse(BaseModel):
    topic_id: UUID
    message: str
    input_tokens: int
    output_tokens: int
    total_tokens: int
