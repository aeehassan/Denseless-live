from pydantic import BaseModel
from typing import List, Optional, Any, Dict
from uuid import UUID


# ── Pydantic Models ──────────────────────────────────────────────────────────

# Sidebar Schemas
class TopicItem(BaseModel):
    id: UUID
    title: str

class CourseSidebarItem(BaseModel):
    id: UUID
    name: str
    topics: List[TopicItem]

# Card Schemas
class QuizCard(BaseModel):
    id: str
    name: str
    title: str
    status: str  # "completed", "locked", "available"
    score: Optional[str] = None
    due_date: Optional[str] = None
    quiz_id: Optional[str] = None

class TopicQuizzesResponse(BaseModel):
    topic_title: str
    cards: List[QuizCard]

class TriggerQuizRequest(BaseModel):
    quiz_id: UUID
    simulated_today: str | None = None  # ISO date "YYYY-MM-DD" — dev/testing only

# Secure Generation Schemas
class QuizQuestionPublic(BaseModel):
    question_id: UUID
    level: str
    question: str

class GenerateQuizResponse(BaseModel):
    status: str
    message: Optional[str] = None
    phase: Optional[str] = None
    next_quiz_date: Optional[str] = None
    quiz_id: Optional[str] = None
    quiz: Optional[List[QuizQuestionPublic]] = None

# For eval chain
# ── REQUEST SCHEMAS ──
class StudentAnswer(BaseModel):
    question_id: UUID
    student_answer: str

class QuizSubmitRequest(BaseModel):
    quiz_phase: str  # "pre_test" | "post_test" | "revision"
    answers: List[StudentAnswer]

# ── RESPONSE SCHEMAS ──
class GradedQuestion(BaseModel):
    question_id: UUID
    level: str
    question: str
    student_answer: str
    model_answer: str
    score: float
    explanation: str

class QuizSubmitResponse(BaseModel):
    status: str
    total_score: float
    feedback: str
    questions: List[GradedQuestion]

class QuizFeedbackResponse(BaseModel):
    status: str
    total_score: float
    feedback: str
    questions: List[GradedQuestion]