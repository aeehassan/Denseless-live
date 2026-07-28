from fastapi import APIRouter, Depends, HTTPException, Query, status, Request
from datetime import datetime, timezone, date
from collections import OrderedDict
import re
import logging
from typing import Any
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from uuid import UUID
from app.database import supabase
from app.dependencies import get_current_user
from app.schemas.analytics import (
    TopicPerformance,
    CoursePerformance,
    AggregatedTokenHistory,
    RecentFeedback,
    AnalyticsDashboardResponse,
    UpdateLearningPaceRequest,
    UpdateLearningPaceResponse,
    ScoreRecord,
    DateRangeTokenHistoryResponse,
    TopicDetailModalResponse,
)

logger = logging.getLogger(__name__)

templates = Jinja2Templates(directory="templates")
router = APIRouter(prefix="/analytics", tags=["Analytics"])


@router.get("/", response_model=AnalyticsDashboardResponse)
def get_analytics_dashboard(
    request: Request, current_user: dict = Depends(get_current_user)
):
    user_id = current_user["user_id"]

    # ── 1. Fetch Learning Pace ──────────────────────────────────────────────
    try:
        profile_res = (
            supabase.table("learner_profiles")
            .select("learning_pace","tokens_remaining")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
    except Exception as e:
        logger.error(f"Error fetching learning pace for user {user_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to retrieve learner profile.",
        )

    if not profile_res.data:
        raise HTTPException(status_code=404, detail="Learner profile not found.")

    profile_data = profile_res.data[0]
    learning_pace = profile_data.get("learning_pace") or "average"
    
    # Extract and format the tokens with a comma separator
    raw_tokens = profile_data.get("tokens_remaining") or 0
    formatted_tokens = f"{raw_tokens:,}"

    # ── 2. Fetch Courses and Nested Topics ──────────────────────────────────
    try:
        courses_res = (
            supabase.table("courses")
            .select("id, name, topics(id, title)")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .execute()
        )
    except Exception as e:
        logger.error(f"Error fetching courses/topics for user {user_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to retrieve course data.",
        )

    formatted_courses = []
    for c in courses_res.data:
        formatted_courses.append(
            {
                "id": c["id"],
                "name": c["name"],
                "topics": c.get("topics") or [],
            }
        )

    # ── 3. Aggregate Token History (Last 3 Dates) ───────────────────────────
    try:
        tokens_res = (
            supabase.table("token_history")
            .select("input_tokens, output_tokens, total_tokens, created_at")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .limit(200)
            .execute()
        )
    except Exception as e:
        logger.error(f"Error fetching token history for user {user_id}: {e}")
        # Graceful degradation: return empty token history rather than failing the whole dashboard
        tokens_res = type("obj", (object,), {"data": []})

    aggregated_tokens = OrderedDict()

    for row in tokens_res.data:
        raw_date = row["created_at"].split("T")[0]
        date_obj = datetime.strptime(raw_date, "%Y-%m-%d")
        pretty_date = date_obj.strftime("%b %d, %Y")

        if pretty_date not in aggregated_tokens:
            if len(aggregated_tokens) >= 3:
                continue
            aggregated_tokens[pretty_date] = {
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
            }

        aggregated_tokens[pretty_date]["input_tokens"] += row.get("input_tokens") or 0
        aggregated_tokens[pretty_date]["output_tokens"] += row.get("output_tokens") or 0
        aggregated_tokens[pretty_date]["total_tokens"] += row.get("total_tokens") or 0

    formatted_token_history = [
        {"date": date, **counts} for date, counts in aggregated_tokens.items()
    ]

    # ── 4. Fetch Recent Feedback (Last 2) ───────────────────────────────────
    try:
        feedback_res = (
            supabase.table("quizzes")
            .select("feedback, created_at, topics!inner(courses(name))")
            .eq("user_id", user_id)
            .not_.is_("feedback", "null")
            .order("created_at", desc=True)
            .limit(2)
            .execute()
        )
    except Exception as e:
        logger.error(f"Error fetching recent feedback for user {user_id}: {e}")
        # Graceful degradation
        feedback_res = type("obj", (object,), {"data": []})

    formatted_feedback = []
    today = datetime.now(timezone.utc).date()

    for row in feedback_res.data:
        tp = row.get("topics") or {}
        cs = tp.get("courses") or {}
        course_name = cs.get("name") or "Unknown Course"

        raw_date = row["created_at"].split("T")[0]
        score_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
        delta_days = (today - score_date).days

        if delta_days == 0:
            days_ago_str = "Today"
        elif delta_days == 1:
            days_ago_str = "1 day ago"
        else:
            days_ago_str = f"{delta_days} days ago"

        raw_feedback = row["feedback"]
        sentences = re.split(r"(?<=[.!?]) +", raw_feedback)
        short_feedback = " ".join(sentences[:2]).strip()

        formatted_feedback.append(
            {
                "feedback": short_feedback,
                "course_name": course_name,
                "days_ago": days_ago_str,
            }
        )

    return templates.TemplateResponse(
        request=request,
        name="analytics.html",
        context={
            "request": request,
            "learning_pace": learning_pace,
            "tokens_remaining": formatted_tokens,
            "courses": formatted_courses,
            "token_history": formatted_token_history,
            "recent_feedback": formatted_feedback,
        }
    )


@router.patch("/learning-pace", response_model=UpdateLearningPaceResponse)
def update_learning_pace(
    payload: UpdateLearningPaceRequest, current_user: dict = Depends(get_current_user)
):
    user_id = current_user["user_id"]

    try:
        update_res = (
            supabase.table("learner_profiles")
            .update({"learning_pace": payload.learning_pace})
            .eq("user_id", user_id)
            .execute()
        )
    except Exception as e:
        logger.error(f"Potential phantom update on learning pace for {user_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Network error while updating pace. Your change may have been saved, please refresh to verify.",
        )

    if not update_res.data:
        raise HTTPException(
            status_code=404, detail="Learner profile not found for this user."
        )

    return UpdateLearningPaceResponse(
        message="Learning pace updated successfully.",
        learning_pace=update_res.data[0]["learning_pace"],
    )


@router.get("/topics/{topic_id}", response_model=TopicDetailModalResponse)
def get_topic_details(topic_id: UUID, current_user: dict = Depends(get_current_user)):
    user_id = current_user["user_id"]

    # ── 1. Fetch Student Topic Data & Title ─────────────────────────────────
    try:
        st_res = (
            supabase.table("student_topics")
            .select("id, weak_areas, strong_areas, topics!inner(title)")
            .eq("topic_id", str(topic_id))
            .eq("user_id", user_id)
            .execute()
        )
    except Exception as e:
        logger.error(f"Error fetching student topic {topic_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to retrieve topic details.",
        )

    if not st_res.data:
        raise HTTPException(
            status_code=404, detail="Topic details not found for this user."
        )

    student_topic = st_res.data[0]
    student_topic_id = student_topic["id"]

    topics_data = student_topic.get("topics") or {}
    topic_title = topics_data.get("title") or "Unknown Topic"
    weak_areas = student_topic.get("weak_areas") or []
    strong_areas = student_topic.get("strong_areas") or []

    # ── 2. Fetch Associated Scores ──────────────────────────────────────────
    try:
        scores_res = (
            supabase.table("topic_scores")
            .select("score_type, attempt_number, score")
            .eq("student_topic_id", student_topic_id)
            .order("score_type", desc=False)
            .order("attempt_number", desc=False)
            .execute()
        )
    except Exception as e:
        logger.error(f"Error fetching topic scores for {student_topic_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to retrieve topic scores.",
        )

    formatted_scores = []

    for row in scores_res.data:
        score_type = row.get("score_type")
        attempt_num = row.get("attempt_number")
        raw_score = row.get("score")

        test_display = score_type.capitalize()
        if score_type == "comprehension":
            type_display = "Pre" if attempt_num == 0 else "Post"
        else:
            type_display = str(attempt_num)

        formatted_scores.append(
            ScoreRecord(test=test_display, type=type_display, score=raw_score)
        )

    return TopicDetailModalResponse(
        topic_id=topic_id,
        title=topic_title,
        weak_areas=weak_areas,
        strong_areas=strong_areas,
        scores=formatted_scores,
    )


@router.get("/token-history/range", response_model=DateRangeTokenHistoryResponse)
def get_token_history_by_date(
    start_date: date = Query(..., description="Start date in YYYY-MM-DD format"),
    end_date: date = Query(..., description="End date in YYYY-MM-DD format"),
    current_user: dict = Depends(get_current_user),
):
    if start_date > end_date:
        raise HTTPException(
            status_code=400, detail="Start date cannot be after end date."
        )

    delta = end_date - start_date
    if delta.days > 30:
        raise HTTPException(
            status_code=400,
            detail="Date range too wide. Please select a maximum of 30 days.",
        )

    user_id = current_user["user_id"]
    start_date_str = f"{start_date}T00:00:00.000Z"
    end_date_inclusive = f"{end_date}T23:59:59.999Z"

    try:
        tokens_res = (
            supabase.table("token_history")
            .select("input_tokens, output_tokens, total_tokens, created_at")
            .eq("user_id", user_id)
            .gte("created_at", start_date_str)
            .lte("created_at", end_date_inclusive)
            .order("created_at", desc=True)
            .limit(3000)
            .execute()
        )
    except Exception as e:
        logger.error(f"Error fetching specific token history range for {user_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to retrieve token history range.",
        )

    aggregated_tokens = OrderedDict()

    for row in tokens_res.data:
        raw_date = row["created_at"].split("T")[0]
        date_obj = datetime.strptime(raw_date, "%Y-%m-%d")
        pretty_date = date_obj.strftime("%b %d, %Y")

        if pretty_date not in aggregated_tokens:
            aggregated_tokens[pretty_date] = {
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
            }

        aggregated_tokens[pretty_date]["input_tokens"] += row.get("input_tokens") or 0
        aggregated_tokens[pretty_date]["output_tokens"] += row.get("output_tokens") or 0
        aggregated_tokens[pretty_date]["total_tokens"] += row.get("total_tokens") or 0

    formatted_token_history = [
        {"date": d, **counts} for d, counts in aggregated_tokens.items()
    ]

    return DateRangeTokenHistoryResponse(
        token_history=formatted_token_history, start_date=start_date, end_date=end_date
    )
