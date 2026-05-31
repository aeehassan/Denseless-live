from fastapi import APIRouter, Depends, HTTPException, Query
from datetime import datetime, timezone, date
from collections import OrderedDict
import re
from typing import Any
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

router = APIRouter(prefix="/analytics", tags=["Analytics"])


@router.get("/", response_model=AnalyticsDashboardResponse)
def get_analytics_dashboard(current_user: dict = Depends(get_current_user)):
    """
    Fetches the aggregated data required for the Learner Analytics UI:
    1. All user courses and their nested topics.
    2. The user's current learning pace.
    3. The last 3 days of token history (aggregated by date).
    4. The last 2 recent revision feedbacks.
    """
    user_id = current_user["user_id"]

    # ── 1. Fetch Learning Pace ──────────────────────────────────────────────
    profile_res = (
        supabase.table("learner_profiles")
        .select("learning_pace")
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    if not profile_res.data:
        raise HTTPException(status_code=404, detail="Learner profile not found.")

    # Default to average if null (like original notes)
    learning_pace = profile_res.data[0].get("learning_pace") or "average"

    # ── 2. Fetch Courses and Nested Topics ──────────────────────────────────
    # Supabase allows nested selects based on Foreign Keys!
    courses_res = (
        supabase.table("courses")
        .select("id, name, topics(id, title)")
        .eq("user_id", user_id)
        .order("created_at", desc=True)
        .execute()
    )

    formatted_courses = []
    for c in courses_res.data:
        formatted_courses.append(
            {
                "id": c["id"],
                "name": c["name"],
                # Supabase returns the nested relation as a list of dicts
                "topics": c.get("topics") or [],
            }
        )

    # ── 3. Aggregate Token History (Last 3 Dates) ───────────────────────────
    # We fetch the recent rows and aggregate them dynamically in Python
    tokens_res = (
        supabase.table("token_history")
        .select("input_tokens, output_tokens, total_tokens, created_at")
        .eq("user_id", user_id)
        .order("created_at", desc=True)
        .limit(200)  # Fetch enough rows to guarantee we hit 3 distinct dates
        .execute()
    )

    aggregated_tokens = OrderedDict()

    for row in tokens_res.data:
        # Extract just the date part (YYYY-MM-DD)
        raw_date = row["created_at"].split("T")[0]

        # Parse to a pretty format like "Oct 25, 2024"
        date_obj = datetime.strptime(raw_date, "%Y-%m-%d")
        pretty_date = date_obj.strftime("%b %d, %Y")

        if pretty_date not in aggregated_tokens:
            # Stop if we already have 3 distinct dates collected
            if len(aggregated_tokens) >= 3:
                continue
            # Initialize new date bucket
            aggregated_tokens[pretty_date] = {
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
            }

        # Aggregate the counts (ignoring the 'chain' column per requirements)
        aggregated_tokens[pretty_date]["input_tokens"] += row.get("input_tokens") or 0
        aggregated_tokens[pretty_date]["output_tokens"] += row.get("output_tokens") or 0
        aggregated_tokens[pretty_date]["total_tokens"] += row.get("total_tokens") or 0

    # Convert the dict to the final list shape
    formatted_token_history = [
        {"date": date, **counts} for date, counts in aggregated_tokens.items()
    ]

    # ── 4. Fetch Recent Feedback (Last 2) ───────────────────────────────────
    # Updated to target quizzes, use direct user_id, and sort by created_at
    feedback_res = (
        supabase.table("quizzes")
        .select("feedback, created_at, topics!inner(courses(name))")
        .eq("user_id", user_id)
        .not_.is_("feedback", "null")
        .order("created_at", desc=True)
        .limit(2)
        .execute()
    )

    formatted_feedback = []
    today = datetime.now(timezone.utc).date()

    for row in feedback_res.data:
        # Traverse the simplified nested dictionary
        tp = row.get("topics") or {}
        cs = tp.get("courses") or {}
        course_name = cs.get("name") or "Unknown Course"

        # Calculate "Days Ago" using created_at timestamp
        raw_date = row["created_at"].split("T")[0]
        score_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
        delta_days = (today - score_date).days

        if delta_days == 0:
            days_ago_str = "Today"
        elif delta_days == 1:
            days_ago_str = "1 day ago"
        else:
            days_ago_str = f"{delta_days} days ago"

        # Limit feedback to exactly two sentences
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

    # ── 5. Construct and Return Final Payload ───────────────────────────────
    return AnalyticsDashboardResponse(
        learning_pace=learning_pace,
        courses=formatted_courses,
        token_history=formatted_token_history,
        recent_feedback=formatted_feedback,
    )


@router.patch("/learning-pace", response_model=UpdateLearningPaceResponse)
def update_learning_pace(
    payload: UpdateLearningPaceRequest, current_user: dict = Depends(get_current_user)
):
    """
    Updates the learning pace preference for the authenticated user.
    """
    user_id = current_user["user_id"]

    # Execute the update against the learner_profiles table
    update_res = (
        supabase.table("learner_profiles")
        .update({"learning_pace": payload.learning_pace})
        .eq("user_id", user_id)
        .execute()
    )

    # Check if a row was actually updated (in case the profile is missing)
    if not update_res.data:
        raise HTTPException(
            status_code=404, detail="Learner profile not found for this user."
        )

    return UpdateLearningPaceResponse(
        message="Learning pace updated successfully.",
        learning_pace=update_res.data[0]["learning_pace"],
    )

@router.get("/topics/{topic_id}", response_model=TopicDetailModalResponse)
def get_topic_details(
    topic_id: UUID,
    current_user: dict = Depends(get_current_user)
):
    """
    Fetches the detailed performance data for a specific topic, 
    including weak/strong areas and all comprehension/retention scores.
    """
    user_id = current_user["user_id"]

    # ── 1. Fetch Student Topic Data & Title ─────────────────────────────────
    # We use !inner to ensure we only get a result if the topic exists and belongs to the user
    st_res = (
        supabase.table("student_topics")
        .select("id, weak_areas, strong_areas, topics!inner(title)")
        .eq("topic_id", str(topic_id))
        .eq("user_id", user_id)
        .execute()
    )

    if not st_res.data:
        raise HTTPException(
            status_code=404, 
            detail="Topic details not found for this user."
        )

    student_topic = st_res.data[0]
    student_topic_id = student_topic["id"]
    
    # Extract nested title safely
    topics_data = student_topic.get("topics") or {}
    topic_title = topics_data.get("title") or "Unknown Topic"

    # Handle potentially null arrays
    weak_areas = student_topic.get("weak_areas") or []
    strong_areas = student_topic.get("strong_areas") or []

    # ── 2. Fetch Associated Scores ──────────────────────────────────────────
    scores_res = (
        supabase.table("topic_scores")
        .select("score_type, attempt_number, score")
        .eq("student_topic_id", student_topic_id)
        .order("score_type", desc=False) # Groups comprehension before retention alphabetically
        .order("attempt_number", desc=False) # Orders attempts 1, 2, 3 sequentially
        .execute()
    )

    formatted_scores = []
    
    for row in scores_res.data:
        score_type = row.get("score_type") # 'comprehension' or 'retention' [cite: 133]
        attempt_num = row.get("attempt_number") # int 
        raw_score = row.get("score") # float [cite: 135]

        # Format the UI strings
        test_display = score_type.capitalize()
        
        # UI Logic: Comprehension uses Pre/Post, Retention uses numbers
        if score_type == "comprehension":
            type_display = "Pre" if attempt_num == 0 else "Post"
        else:
            type_display = str(attempt_num)

        formatted_scores.append(
            ScoreRecord(
                test=test_display,
                type=type_display,
                score=raw_score
            )
        )

    # ── 3. Construct Final Payload ──────────────────────────────────────────
    return TopicDetailModalResponse(
        topic_id=topic_id,
        title=topic_title,
        weak_areas=weak_areas,
        strong_areas=strong_areas,
        scores=formatted_scores
    )

@router.get("/token-history/range", response_model=DateRangeTokenHistoryResponse)
def get_token_history_by_date(
    start_date: date = Query(..., description="Start date in YYYY-MM-DD format"),
    end_date: date = Query(..., description="End date in YYYY-MM-DD format"),
    current_user: dict = Depends(get_current_user)
):
    """
    Fetches token history bounded by specific dates, aggregated per day.
    Enforces a strict 30-day maximum window to protect server memory.
    """
    # ── 1. Validate the Time Boundaries ─────────────────────────────────────
    if start_date > end_date:
        raise HTTPException(
            status_code=400, 
            detail="Start date cannot be after end date."
        )
    
    delta = end_date - start_date
    if delta.days > 30:
        raise HTTPException(
            status_code=400, 
            detail="Date range too wide. Please select a maximum of 30 days."
        )

    user_id = current_user["user_id"]

    # ── 2. Format Timestamps for Supabase ───────────────────────────────────
    # Since created_at is a timestamptz, we append precise time boundaries 
    # so the entire end_date is included in the search.
    start_date_str = f"{start_date}T00:00:00.000Z"
    end_date_inclusive = f"{end_date}T23:59:59.999Z"

    # ── 3. Execute the Query ────────────────────────────────────────────────
    tokens_res = (
        supabase.table("token_history")
        .select("input_tokens, output_tokens, total_tokens, created_at")
        .eq("user_id", user_id)
        .gte("created_at", start_date_str)
        .lte("created_at", end_date_inclusive)
        .order("created_at", desc=True)
        .limit(3000) # Circuit breaker cap
        .execute()
    )

    # ── 4. Aggregate the Results ────────────────────────────────────────────
    aggregated_tokens = OrderedDict()
    
    for row in tokens_res.data:
        raw_date = row["created_at"].split("T")[0]
        date_obj = datetime.strptime(raw_date, "%Y-%m-%d")
        pretty_date = date_obj.strftime("%b %d, %Y")

        if pretty_date not in aggregated_tokens:
            aggregated_tokens[pretty_date] = {
                "input_tokens": 0, 
                "output_tokens": 0, 
                "total_tokens": 0
            }
        
        aggregated_tokens[pretty_date]["input_tokens"] += (row.get("input_tokens") or 0)
        aggregated_tokens[pretty_date]["output_tokens"] += (row.get("output_tokens") or 0)
        aggregated_tokens[pretty_date]["total_tokens"] += (row.get("total_tokens") or 0)

    # Convert OrderedDict to List
    formatted_token_history = [
        {"date": d, **counts} for d, counts in aggregated_tokens.items()
    ]

    return DateRangeTokenHistoryResponse(
        token_history=formatted_token_history,
        start_date=start_date,
        end_date=end_date
    )