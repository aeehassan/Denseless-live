import logging
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, status, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from app.database import supabase
from app.dependencies import get_current_user
from app.schemas.dashboard import (
    LastAccessedTopic,
    UpcomingRevision,
    DashboardResponse,
)

logger = logging.getLogger(__name__)

templates = Jinja2Templates(directory="templates")
router = APIRouter(prefix="/dashboard", tags=["Dashboard"])


def format_token_count(num: int) -> str:
    if num >= 1_000_000:
        return f"{num / 1_000_000:.2f}M".replace(".00", "")
    elif num >= 1_000:
        return f"{num / 1_000:.0f}k"
    return str(num)


@router.get("/")
def get_dashboard_data(
    request: Request, current_user: dict = Depends(get_current_user)
):
    """
    Fetches and formats all data required for the student dashboard UI.
    Returns a rendered Jinja2 HTML template.
    """
    user_id = current_user["user_id"]

    # ── 1. Fetch User Data (Name) ───────────────────────────────────────────
    try:
        user_res = (
            supabase.table("users").select("name").eq("id", user_id).limit(1).execute()
        )
        full_name = user_res.data[0]["name"] if user_res.data else "Student"
        first_name = full_name.split(" ")[0]
    except Exception as e:
        logger.error(f"Error fetching user data for dashboard (User {user_id}): {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to load dashboard data.",
        )

    # ── 2. Fetch Learner Profile (Pace & Tokens) ────────────────────────────
    try:
        profile_res = (
            supabase.table("learner_profiles")
            .select("learning_pace, tokens_remaining, tokens_used")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        profile = profile_res.data[0] if profile_res.data else {}
        learning_pace = profile.get("learning_pace") or "average"
        tokens_remaining = profile.get("tokens_remaining") or 0
        tokens_used = profile.get("tokens_used") or 0
        total_tokens = tokens_remaining + tokens_used
    except Exception as e:
        logger.error(
            f"Error fetching learner profile for dashboard (User {user_id}): {e}"
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to load profile data.",
        )

    # ── 3. Fetch Last Accessed Topic (Jump Back In) ─────────────────────────
    try:
        recent_topic_res = (
            supabase.table("student_topics")
            .select("topic_id, updated_at, topics!inner(title, courses!inner(name))")
            .eq("user_id", user_id)
            .order("updated_at", desc=True)
            .limit(1)
            .execute()
        )
        last_topic = None
        if recent_topic_res.data:
            topic_data = recent_topic_res.data[0].get("topics") or {}
            course_data = topic_data.get("courses") or {}

            last_topic = {
                "topic_id": recent_topic_res.data[0]["topic_id"],
                "topic_title": topic_data.get("title", "Unknown Topic"),
                "course_name": course_data.get("name", "Unknown Course"),
                "updated_at": recent_topic_res.data[0]["updated_at"],
            }
    except Exception as e:
        logger.error(f"Error fetching last accessed topic (User {user_id}): {e}")
        last_topic = None

    # ── 4. Fetch Revision Timeline (Upcoming Gates) ─────────────────────────
    today_str = datetime.now().date().isoformat()
    upcoming_revisions = []

    try:
        gates_res = (
            supabase.table("revision_gates")
            .select(
                "gate_number, scheduled_date, student_topics!inner(topics!inner(title))"
            )
            .eq("student_topics.user_id", user_id)
            .eq("status", "locked")
            .gte("scheduled_date", today_str)
            .order("scheduled_date", desc=False)
            .limit(15)
            .execute()
        )

        topic_counts = {}

        for gate in gates_res.data or []:
            if len(upcoming_revisions) >= 5:
                break

            date_obj = datetime.strptime(gate["scheduled_date"], "%Y-%m-%d")

            st = gate.get("student_topics") or {}
            tp = st.get("topics") or {}
            topic_title = tp.get("title", "Unknown Topic")

            if topic_title not in topic_counts:
                topic_counts[topic_title] = 0

            if topic_counts[topic_title] < 2:
                upcoming_revisions.append(
                    {
                        "month": date_obj.strftime("%b").upper(),
                        "day": date_obj.strftime("%d"),
                        "gate_name": f"Revision {gate['gate_number']}",
                        "topic_title": topic_title,
                    }
                )
                topic_counts[topic_title] += 1

    except Exception as e:
        logger.error(f"Error fetching upcoming revisions (User {user_id}): {e}")

    # ── 5. Build Context and Return Template ────────────────────────────────
    context = {
        "request": request,
        "first_name": first_name,
        "learning_pace": learning_pace.capitalize(),
        "tokens_remaining_exact": f"{tokens_remaining:,}",
        "tokens_used_formatted": format_token_count(tokens_used),
        "total_tokens_formatted": format_token_count(total_tokens),
        # ADDED THESE TWO LINES FOR THE JS MATH:
        "raw_tokens_used": tokens_used,
        "raw_total_tokens": total_tokens,
        "last_topic": last_topic,
        "upcoming_revisions": upcoming_revisions,
    }

    return templates.TemplateResponse(
        request=request, name="dashboard.html", context=context
    )


@router.get("/resume")
def resume_study_redirect(current_user: dict = Depends(get_current_user)):
    """
    Fetches the user's most recently accessed topic and issues a
    server-side redirect to the AI Workspace context endpoint.
    """
    user_id = current_user["user_id"]

    try:
        recent_topic_res = (
            supabase.table("student_topics")
            .select("topic_id")
            .eq("user_id", user_id)
            .order("updated_at", desc=True)
            .limit(1)
            .execute()
        )
    except Exception as e:
        logger.error(f"Database error finding resume topic for User {user_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to retrieve resume context.",
        )

    if not recent_topic_res.data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No recent topics found to resume.",
        )

    topic_id = recent_topic_res.data[0]["topic_id"]

    # Issues a 307 Temporary Redirect to your AI Workspace endpoint
    return RedirectResponse(url=f"/workspace/{topic_id}")
