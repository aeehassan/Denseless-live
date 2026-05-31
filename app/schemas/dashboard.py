from pydantic import BaseModel
from typing import List, Optional
from datetime import datetime
from uuid import UUID

class LastAccessedTopic(BaseModel):
    topic_id: UUID
    topic_title: str
    course_name: str
    updated_at: datetime

class UpcomingRevision(BaseModel):
    month: str
    day: str
    gate_name: str
    topic_title: str

class DashboardResponse(BaseModel):
    first_name: str
    learning_pace: str
    tokens_remaining_exact: str
    tokens_used_formatted: str
    total_tokens_formatted: str
    last_topic: Optional[LastAccessedTopic]
    upcoming_revisions: List[UpcomingRevision]