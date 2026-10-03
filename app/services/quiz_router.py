"""
quiz_router.py
─────────────────────────────────────────────────────────────────────────────
Parent orchestrator for the adaptive quiz pipeline.

Handles relational record initialization, phase detection, notes_reviewed gating,
spaced repetition schedule generation, and adaptive retrieval routing before
delegating to run_quiz_chain.

Pipeline phases (detected via relational database queries):

    Phase 1 — Pre-Test:
        No comprehension scores exist in topic_scores for this student_topic.
        Broad retrieval. No history yet.

    Phase 2 — Post-Test:
        Exactly 1 comprehension score exists AND notes_reviewed = True in student_topics.
        Broad retrieval. Measures learning gain after notes intervention.
        Blocked if notes_reviewed = False — student must read notes first.

    Phase 3 — Schedule Generation:
        Exactly 1 retention score exists AND no rows exist in revision_gates.
        Spaced repetition schedule generated and batch-inserted into revision_gates.
        First revision date is tomorrow — quiz not served immediately.

    Phase 4 — Revision Quiz:
        revision_gates exist AND today matches a 'locked' scheduled_date.
        Adaptive retrieval — targets weak sections (from student_topics) only if any exist.

When FastAPI is integrated, wrap handle_quiz_request() in a POST route handler
inside app/routers/quiz.py with minimal changes.

Dev usage:
    from app.services.quiz_router import handle_quiz_request

    # 1. Standard run (uses current system date)
    result = handle_quiz_request(
        user_id   = "123e4567-e89b-12d3-a456-426614174000", # UUID
        quiz_id   = "123e4567-e89b-12d3-a456-426614174000", # UUID
        course_id = "987f6543-a21b-34c5-d678-901234567000", # UUID
        topic_id  = "555a1111-b22c-33d4-e555-666677778000", # UUID
        store     = supabase_store,
        llm       = ollama_llm,
    )

    # 2. Time-travel testing (simulates a future date to test scheduled quizzes)
    result = handle_quiz_request(
        user_id         = "123e4567-e89b-12d3-a456-426614174000",
        quiz_id   = "123e4567-e89b-12d3-a456-426614174000", # UUID
        course_id       = "987f6543-a21b-34c5-d678-901234567000",
        topic_id        = "555a1111-b22c-33d4-e555-666677778000",
        store           = supabase_store,
        llm             = gemini_llm,
        simulated_today = "2026-05-11"  # Optional: ISO date string - YYYY-MM-DD
    )

    if result["status"] == "ok":
        quiz = result["quiz"]       # dict — 10 questions
        quiz_id = result["quiz_id"] # UUID string of saved Supabase record
    else:
        print(result["message"])    # e.g. "Please complete your study notes first."
"""

from datetime import date, timedelta
from typing import Any

from langchain_core.language_models import BaseChatModel
from app.agent.rag.ingestion.vector_store import SupabaseStore
from app.database import supabase

from app.agent.rag.chains.quiz_chain import run_quiz_chain

# ─────────────────────────────────────────────────────────────────────────────
# STORAGE
# ─────────────────────────────────────────────────────────────────────────────

# Spaced repetition intervals in days (anchored to post-test date)
_REVISION_INTERVALS_DAYS = [1, 3, 7, 14]


# ─────────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────────


def _load_profile(student_id: str) -> dict:
    """
    Loads the learner profile from the Supabase database.

    Args:
        student_id (str): Unique student identifier (UUID mapping to user_id).

    Returns:
        dict: Parsed learner profile containing database row values.

    Raises:
        ValueError: If the profile row does not exist for the given user.
        Exception:  If the database request fails (handled by the Supabase client).

    Example:
        profile = _load_profile("123e4567-e89b-12d3-a456-426614174000")
        # profile → {"id": "...", "user_id": "...", "learning_pace": "average", "tokens_remaining": 1000000, ...}
    """
    # Query the learner_profiles table for the specific user
    response = (
        supabase.table("learner_profiles")
        .select("*")
        .eq("user_id", student_id)
        .execute()
    )

    # The Supabase Python client returns a list in response.data
    if not response.data:
        raise ValueError(
            f"Learner profile not found for student '{student_id}'. "
            f"Ensure the user profile was created during registration."
        )

    return response.data[0]


def _save_profile(student_id: str, profile: dict) -> None:
    """
    Updates the learner profile in the Supabase database.

    Args:
        student_id (str):  Unique student identifier (UUID mapping to user_id).
        profile    (dict): Updated profile dict containing valid table columns
                           (e.g., 'learning_pace', 'strong_topics').

    Raises:
        ValueError: If the update operation fails or the user does not exist.
        Exception:  If the database request fails (handled by the Supabase client).

    Example:
        updated_data = {"learning_pace": "fast", "tokens_used": 1500}
        _save_profile("123e4567-e89b-12d3-a456-426614174000", updated_data)
        # Updates the specific columns in the learner_profiles table
    """
    # Perform an update operation targeting the specific user_id
    response = (
        supabase.table("learner_profiles")
        .update(profile)
        .eq("user_id", student_id)
        .execute()
    )

    if not response.data:
        raise ValueError(
            f"Failed to update profile for student '{student_id}'. "
            f"The user might not exist in the database."
        )

    print(f"[quiz_router] Profile updated in database for user: {student_id}")


def _ensure_topic(user_id: str, topic_id: str) -> dict:
    """
    Ensures the student_topic record exists for a given user and topic.

    Initialises the student_topic structure in the database if this is the first time
    the student is interacting with this topic.

    Args:
        user_id  (str): Unique student identifier (UUID).
        topic_id (str): Unique topic identifier (UUID).

    Returns:
        dict: The student_topic row (initialised or existing).

    Example:
        topic_data = _ensure_topic("user-uuid", "topic-uuid")
        # topic_data → {"id": "...", "notes_reviewed": False, "weak_areas": [], "strong_areas": []}
    """
    # Check if the relational record already exists
    response = (
        supabase.table("student_topics")
        .select("*")
        .eq("user_id", user_id)
        .eq("topic_id", topic_id)
        .execute()
    )

    if response.data:
        return response.data[0]

    # If not, insert a new record matching the schema defaults
    new_data = {
        "user_id": user_id,
        "topic_id": topic_id,
        "notes_reviewed": False,
        "weak_areas": [],
        "strong_areas": [],
    }

    insert_response = supabase.table("student_topics").insert(new_data).execute()
    print(
        f"[quiz_router] New student_topic initialised for user '{user_id}' and topic '{topic_id}'"
    )

    return insert_response.data[0]


def _generate_revision_schedule(anchor: date) -> list[dict]:
    """
    Generates the spaced repetition revision schedule anchored to a given date.

    Intervals: +1 day, +3 days, +7 days, +14 days from anchor.
    Each entry initialised with status 'pending' and feedback null.

    Args:
        anchor (date): The date to anchor the schedule to (post-test date).

    Returns:
        list[dict]: Four revision date entries in chronological order.

    Example:
        schedule = _generate_revision_schedule(date(2025, 5, 3))
        # [
        #     {"date": "2025-05-04", "status": "pending", "feedback": null},
        #     {"date": "2025-05-06", "status": "pending", "feedback": null},
        #     {"date": "2025-05-10", "status": "pending", "feedback": null},
        #     {"date": "2025-05-17", "status": "pending", "feedback": null},
        # ]
    """
    schedule = []
    for interval in _REVISION_INTERVALS_DAYS:
        target = anchor + timedelta(days=interval)
        schedule.append(
            {
                "date": target.isoformat(),
                "status": "pending",
                "feedback": None,
            }
        )

    print(f"[quiz_router] Revision schedule generated: {[e['date'] for e in schedule]}")
    return schedule


def _detect_phase(
    student_topic: dict,
    current_date: date,
) -> tuple[str, str | None]:
    """
    Inspects the database records to determine the current quiz phase.

    Phase detection order (evaluated top to bottom — first match wins):

        "pre_test"         comprehension is empty
        "blocked"          comprehension has 1 entry, notes_reviewed = False
        "post_test"        comprehension has 1 entry, notes_reviewed = True
        "schedule_pending" retention has 1 entry, revision_gates empty
        "revision"         revision_gates exist, a locked gate is due today or overdue
        "no_quiz_due"      revision_gates exist, no locked gate is due yet        
        "series_complete"  all revision dates completed

    Args:
        student_topic (dict): The loaded student_topic row from the database.
        current_date  (date): The current date to evaluate against.

    Returns:
        tuple[str, str | None]:
            phase   — one of the phase strings above
            message — human-readable string for non-ok phases, None for ok phases

    Example:
        phase, msg = _detect_phase(student_topic_row, date.today())
        # ("pre_test", None)
    """
    student_topic_id = student_topic["id"]
    notes_reviewed = student_topic.get("notes_reviewed", False)
    # today = current_date.isoformat()

    # Fetch related scores and revision gates using the foreign key
    scores_res = (
        supabase.table("topic_scores")
        .select("*")
        .eq("student_topic_id", student_topic_id)
        .execute()
    )
    gates_res = (
        supabase.table("revision_gates")
        .select("*")
        .eq("student_topic_id", student_topic_id)
        .execute()
    )

    scores = scores_res.data
    revision_gates = gates_res.data

    comprehension = [s for s in scores if s["score_type"] == "comprehension"]
    retention = [s for s in scores if s["score_type"] == "retention"]

    # Phase 1 — Pre-Test
    if not comprehension:
        return "pre_test", None

    # Phase 2 — Post-Test (gated by notes_reviewed)
    if len(comprehension) == 1:
        if not notes_reviewed:
            return (
                "blocked",
                "Please complete your study notes before taking the post-test. "
                "Once you have reviewed the generated notes, you will be able "
                "to take the post-test.",
            )
        return "post_test", None

    # Phase 3 — Schedule generation trigger
    # Triggered immediately after the Post-Test (2nd comprehension score) is completed
    if len(comprehension) == 2 and not revision_gates:
        return "schedule_pending", None

    # Phase 4 — Revision
    if revision_gates:
        # A gate is due if it is still locked and its date is today or earlier.
        # Overdue gates stay available until the student completes them.
        due_gates = [
            g
            for g in revision_gates
            if g["status"] == "locked"
            and date.fromisoformat(g["scheduled_date"]) <= current_date
        ]
        if due_gates:
            return "revision", None

        # Check if all dates are completed
        if all(g["status"] == "completed" for g in revision_gates):
            return (
                "series_complete",
                "You have completed all scheduled revision quizzes for this topic. "
                "Well done.",
            )

        # Find next pending locked date
        locked_gates = [g for g in revision_gates if g["status"] == "locked"]
        if locked_gates:
            locked_gates.sort(key=lambda x: x["scheduled_date"])
            next_gate = locked_gates[0]
            target = date.fromisoformat(next_gate["scheduled_date"])
            days_remaining = (target - current_date).days

            return (
                "no_quiz_due",
                f"No quiz is due today. Your next revision is in "
                f"{days_remaining} day(s), on {next_gate['scheduled_date']}.",
            )

    # Fallback
    return (
        "no_quiz_due",
        "No quiz is currently scheduled. Complete the pre-test to begin.",
    )

def _is_next_revision_overdue(student_topic_id: str, current_date: date) -> bool:
    """
    Returns True if the next quiz to be served is overdue, meaning the oldest
    locked gate that is due has a scheduled_date before today.
    """
    res = (
        supabase.table("revision_gates")
        .select("scheduled_date")
        .eq("student_topic_id", student_topic_id)
        .eq("status", "locked")
        .lte("scheduled_date", current_date.isoformat())
        .order("scheduled_date")
        .limit(1)
        .execute()
    )

    if not res.data:
        return False

    return date.fromisoformat(res.data[0]["scheduled_date"]) < current_date

def _was_overdue_quiz_taken_today(student_topic_id: str, current_date: date) -> bool:
    """
    Returns True if the revision quiz completed today belonged to a gate
    scheduled before today (i.e. the student took an overdue quiz).

    Revision quizzes are completed oldest-first, so the Nth retention attempt
    corresponds to gate_number N.
    """
    score_res = (
        supabase.table("topic_scores")
        .select("attempt_number")
        .eq("student_topic_id", student_topic_id)
        .eq("score_type", "retention")
        .eq("date", current_date.isoformat())
        .order("attempt_number", desc=True)
        .limit(1)
        .execute()
    )
    if not score_res.data:
        return False

    attempt = score_res.data[0]["attempt_number"]

    gate_res = (
        supabase.table("revision_gates")
        .select("scheduled_date")
        .eq("student_topic_id", student_topic_id)
        .eq("gate_number", attempt)
        .limit(1)
        .execute()
    )
    if not gate_res.data:
        return False

    return date.fromisoformat(gate_res.data[0]["scheduled_date"]) < current_date

def _is_revision_already_done(student_topic_id: str, current_date: date) -> bool:
    """
    Checks if a retention (revision) quiz has already been completed today
    for the specific student topic.
    """
    today_str = current_date.isoformat()

    # Query the topic_scores table for today's retention score on this topic
    response = (
        supabase.table("topic_scores")
        .select("id")
        .eq("student_topic_id", student_topic_id)
        .eq("score_type", "retention")
        .eq("date", today_str)
        .execute()
    )

    return len(response.data) > 0


# ─────────────────────────────────────────────────────────────────────────────
# PUBLIC ENTRY POINT
# ─────────────────────────────────────────────────────────────────────────────


def handle_quiz_request(
    user_id: str,
    quiz_id: str,
    course_id: str,
    topic_id: str,
    store: SupabaseStore,
    llm: BaseChatModel,
    simulated_today: str | None = None,
) -> dict[str, Any]:
    """
    Parent orchestrator for the adaptive quiz pipeline.

    Ensures relational records exist, fetches required metadata, detects
    the current phase, applies the notes_reviewed gate, generates the spaced
    repetition schedule when triggered, enforces the one-revision-per-day
    limit, and delegates quiz generation.

    Revision scheduling behaviour:
        - A revision quiz is served when the oldest locked gate is due today
          OR overdue (scheduled_date <= today). Missing a scheduled date no
          longer locks the student out of the quiz.
        - Overdue quizzes are served oldest first, and a gate's
          scheduled_date is never modified, so the date shown on the quiz
          card always remains the original scheduled date.
        - Only one revision quiz can be taken per day. Once a student has
          completed a revision quiz today, any further due quiz is blocked
          until tomorrow.

    Returns a response dict in all cases — never raises to the caller.
    The caller inspects response["status"] to determine next action.

    Args:
        user_id         (str): Unique student identifier (UUID).
        quiz_id         (str): Client generated quiz identifier (UUID).
        course_id       (str): Course identifier (UUID).
        topic_id        (str): Topic identifier (UUID).
        store           (SupabaseStore): Initialised Supabase vector store.
        llm             (BaseChatModel): Initialised LangChain chat model.
        simulated_today (str | None): Optional date override for dev testing.

    Returns:
        dict: Always contains "status" key. Possible shapes:

            Success:
                {
                    "status":  "ok",
                    "phase":   "pre_test | post_test | revision",
                    "quiz":    { ...10 questions... },
                    "quiz_id": "uuid-of-the-saved-quiz-row"
                }

            Blocked (notes not reviewed):
                {
                    "status":  "blocked",
                    "message": "Please complete your study notes before taking the post-test..."
                }

            Blocked (daily revision limit — a revision quiz was already taken
            today). The message depends on the situation:

                Overdue quiz waiting, or an overdue quiz was just taken and
                another gate is scheduled for today:
                {
                    "status":  "blocked",
                    "message": "You've already taken a revision quiz today. "
                               "Your next overdue quiz will be available tomorrow."
                }

                Following the actual scheduled dates:
                {
                    "status":  "blocked",
                    "message": "You have already completed your revision for today. "
                               "Great job! See you at your next scheduled date."
                }

            Not due yet (next gate is in the future):
                {
                    "status":         "no_quiz_due",
                    "message":        "No quiz is due today. Your next revision is in 3 day(s)...",
                    "next_quiz_date": "2025-05-07"
                }

            Schedule created (returned right after the post-test):
                {
                    "status":         "no_quiz_due",
                    "message":        "Great work completing your post-test. Your revision schedule has been set...",
                    "next_quiz_date": "2025-05-07"
                }

            Series complete:
                {
                    "status":  "series_complete",
                    "message": "You have completed all scheduled revision quizzes."
                }

            Error:
                {
                    "status":  "error",
                    "message": "Descriptive error message."
                }
    """    

    # ── Input validation ──────────────────────────────────────────────────────
    for name, val in [
        ("user_id", user_id),
        ("course_id", course_id),
        ("topic_id", topic_id),
    ]:
        if not isinstance(val, str) or not val.strip():
            return {
                "status": "error",
                "message": f"'{name}' must be a non-empty string. Got: {repr(val)}",
            }

    print(
        f"[quiz_router] Request — "
        f"user_id: '{user_id}', course_id: '{course_id}', topic_id: '{topic_id}'"
    )

    # ── Fetch Names from Database ─────────────────────────────────────────────
    # We must resolve the IDs to string names for the LLM prompt and retrieval
    try:
        course_res = (
            supabase.table("courses").select("name").eq("id", course_id).execute()
        )
        if not course_res.data:
            return {"status": "error", "message": f"Course ID '{course_id}' not found."}
        course_name = course_res.data[0]["name"]

        topic_res = (
            supabase.table("topics").select("title").eq("id", topic_id).execute()
        )
        if not topic_res.data:
            return {"status": "error", "message": f"Topic ID '{topic_id}' not found."}
        topic_title = topic_res.data[0]["title"]
    except Exception as e:
        return {
            "status": "error",
            "message": f"Failed to fetch course/topic metadata: {e}",
        }

    # ── Dev Clock Override ──
    current_date = date.today()
    if simulated_today:
        current_date = date.fromisoformat(simulated_today)
        print(
            f"[quiz_router] 🕒 DEV MODE: Simulating today as {current_date.isoformat()}"
        )

    # ── Ensure relational record ──────────────────────────────────────────────
    try:
        student_topic = _ensure_topic(user_id, topic_id)
    except Exception as e:
        return {"status": "error", "message": str(e)}

    # ── Phase detection ───────────────────────────────────────────────────────
    phase, message = _detect_phase(student_topic, current_date)

    print(f"[quiz_router] Phase detected: '{phase}'")

    # ── Daily Limit Gate (Revision Only) ──────────────────────────────────────
    if phase == "revision":
        if _is_revision_already_done(student_topic["id"], current_date):
            overdue_message = (
                "You've already taken a revision quiz today. "
                "Your next overdue quiz will be available tomorrow."
            )
            on_schedule_message = (
                "You have already completed your revision for today. "
                "Great job! See you at your next scheduled date."
            )

            if _is_next_revision_overdue(student_topic["id"], current_date):
                # Scenario 1: the next quiz waiting is overdue
                message = overdue_message
            elif _was_overdue_quiz_taken_today(student_topic["id"], current_date):
                # Scenario 3: an overdue quiz was just taken, and the next
                # gate is scheduled for today
                message = overdue_message
            else:
                # Scenario 2: following the actual scheduled dates
                message = on_schedule_message

            return {"status": "blocked", "message": message}

    # ── Non-quiz phases — return early ────────────────────────────────────────
    if phase == "blocked":
        return {"status": "blocked", "message": message}

    if phase == "no_quiz_due":
        gates_res = (
            supabase.table("revision_gates")
            .select("scheduled_date")
            .eq("student_topic_id", student_topic["id"])
            .eq("status", "locked")
            .order("scheduled_date")
            .limit(1)
            .execute()
        )

        next_date = gates_res.data[0]["scheduled_date"] if gates_res.data else None

        return {
            "status": "no_quiz_due",
            "message": message,
            "next_quiz_date": next_date,
        }

    if phase == "series_complete":
        return {"status": "series_complete", "message": message}

    # ── Phase 3 — Schedule generation ────────────────────────────────────────
    if phase == "schedule_pending":
        print("[quiz_router] Phase 3 triggered — generating revision schedule.")
        schedule = _generate_revision_schedule(anchor=current_date)

        gates_data = [
            {
                "student_topic_id": student_topic["id"],
                "gate_number": idx + 1,
                "scheduled_date": entry["date"],
                "status": "locked",
            }
            for idx, entry in enumerate(schedule)
        ]

        try:
            supabase.table("revision_gates").insert(gates_data).execute()
        except Exception as e:
            return {"status": "error", "message": f"Failed to save schedule: {e}"}

        return {
            "status": "no_quiz_due",
            "message": (
                f"Great work completing your post-test. Your revision schedule "
                f"has been set. First revision: {schedule[0]['date']}."
            ),
            "next_quiz_date": schedule[0]["date"],
        }

    # ── Phases that serve a quiz: pre_test, post_test, revision ──────────────

    weak_areas = student_topic.get("weak_areas", [])

    if phase in ("pre_test", "post_test"):
        weak_areas = []

    print(
        f"[quiz_router] Retrieval strategy — "
        f"{'broad' if not weak_areas else f'adaptive ({len(weak_areas)} section(s))'}"
    )

    # ── Call quiz chain ───────────────────────────────────────────────────────
    try:
        # Pass the resolved string names and mapped variables down to the chain
        response = run_quiz_chain(
            student_id=user_id,
            course=course_name,
            topic=topic_title,
            weak_areas=weak_areas,
            quiz_id=quiz_id,
            phase=phase,
            store=store,
            llm=llm,
        )
    except (ValueError, RuntimeError) as e:
        return {"status": "error", "message": str(e)}
    except Exception as e:
        return {
            "status": "error",
            "message": f"Unexpected error during quiz generation: {e}",
        }

    print(f"[quiz_router] Quiz generated successfully for phase '{phase}'.")

    # Return the quiz_id property instead of saved_path
    return {
        "status": "ok",
        "phase": phase,
        "quiz": response.content,
        "quiz_id": response.quiz_id,
    }
