from pydantic import BaseModel
from typing import List, Optional, Literal
from uuid import UUID
from datetime import date

# --- Sub-models for Courses & Topics ---
class TopicPerformance(BaseModel):
    id: UUID
    title: str

class CoursePerformance(BaseModel):
    id: UUID
    name: str
    topics: List[TopicPerformance]

# --- Sub-model for Token History ---
class AggregatedTokenHistory(BaseModel):
    date: str  # Format: "Oct 25, 2024"
    input_tokens: int
    output_tokens: int
    total_tokens: int

# --- Sub-model for Revision Feedback ---
class RecentFeedback(BaseModel):
    feedback: str
    course_name: str
    days_ago: str

# --- The Master Response Model ---
class AnalyticsDashboardResponse(BaseModel):
    learning_pace: str
    courses: List[CoursePerformance]
    token_history: List[AggregatedTokenHistory]
    recent_feedback: List[RecentFeedback]

class UpdateLearningPaceRequest(BaseModel):
    # Enforces the database CHECK IN ('slow', 'average', 'fast')
    learning_pace: Literal['slow', 'average', 'fast']

class UpdateLearningPaceResponse(BaseModel):
    message: str
    learning_pace: str

class ScoreRecord(BaseModel):
    test: str     # e.g., "Comprehension" or "Retention"
    type: str     # e.g., "Pre", "Post", "1", "2"
    score: float  # e.g., 5.0, 7.0, 10.0

class TopicDetailModalResponse(BaseModel):
    topic_id: UUID
    title: str
    weak_areas: List[str]
    strong_areas: List[str]
    scores: List[ScoreRecord]

class DateRangeTokenHistoryResponse(BaseModel):
    token_history: List[AggregatedTokenHistory]
    start_date: date
    end_date: date