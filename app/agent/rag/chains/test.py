"""
quiz_router.py
─────────────────────────────────────────────────────────────────────────────
Parent orchestrator for the adaptive quiz pipeline.

Handles phase detection, notes_reviewed gating, spaced repetition schedule
generation, and adaptive retrieval routing before delegating to run_quiz_chain.

Pipeline phases (detected from learner profile array state):

    Phase 1 — Pre-Test:
        scores.comprehension is empty.
        Broad retrieval. No history yet.

    Phase 2 — Post-Test:
        scores.comprehension has exactly 1 entry AND notes_reviewed = True.
        Broad retrieval. Measures learning gain after notes intervention.
        Blocked if notes_reviewed = False — student must read notes first.

    Phase 3 — Schedule Generation:
        scores.retention has exactly 1 entry AND revision_dates[topic] is empty.
        Spaced repetition schedule generated and saved now.
        First revision date is tomorrow — quiz not served immediately.

    Phase 4 — Revision Quiz:
        revision_dates[topic] exists AND today matches a pending date.
        Adaptive retrieval — targets weak sections only if any exist.

This module is a plain Python callable (no FastAPI) for local dev and testing.
When FastAPI is integrated, wrap handle_quiz_request() in a POST route handler
inside app/routers/quiz.py with minimal changes.

Dev usage:
    from app.services.quiz_router import handle_quiz_request

    # 1. Standard run (uses current system date)
    result = handle_quiz_request(
        student_id = "student_42",
        course     = "Computer Science",
        topic      = "Sorting Algorithms",
        store      = chroma_store,
        llm        = ollama_llm,
    )

    # 2. Time-travel testing (simulates a future date to test scheduled quizzes)
    result = handle_quiz_request(
        student_id      = "student_42",
        course          = "Computer Science",
        topic           = "Sorting Algorithms",
        store           = chroma_store,
        llm             = ollama_llm,
        simulated_today = "2026-05-11"  # Optional: ISO date string - YYYY-MM-DD (Year-Month-Day)
    )

    if result["status"] == "ok":
        quiz = result["quiz"]       # dict — 10 questions
    else:
        print(result["message"])    # e.g. "Read your notes first."
"""


# ─────────────────────────────────────────────────────────────────────────────
# STORAGE
# ─────────────────────────────────────────────────────────────────────────────

_PROFILES_DIR = Path(__file__).parent.parent.parent / "data" / "profiles"

# Spaced repetition intervals in days (anchored to post-test date)
_REVISION_INTERVALS_DAYS = [1, 3, 7, 14]


# ─────────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def _load_profile(student_id: str) -> dict:
    """
    Loads the learner profile JSON from disk.

    Args:
        student_id (str): Unique student identifier.

    Returns:
        dict: Parsed learner profile.

    Raises:
        FileNotFoundError: If the profile file does not exist.
        ValueError:        If the file is not valid JSON.

    Example:
        profile = _load_profile("student_1042")
        # profile → {"topics": {}, "scores": {...}, "revision_dates": {}, ...}
    """


def _save_profile(student_id: str, profile: dict) -> None:
    """
    Writes the updated learner profile back to disk.

    Args:
        student_id (str):  Unique student identifier.
        profile    (dict): Updated profile dict.

    Raises:
        IOError: If the file cannot be written.

    Example:
        _save_profile("student_42", updated_profile)
        # Overwrites data/profiles/student_42.json
    """


def _ensure_topic(profile: dict, topic: str) -> dict:
    """
    Ensures the topic key exists in the profile with all required fields.

    Initialises the topic structure if this is the first time the student
    is taking a quiz on this topic. Mutates profile in place.

    Args:
        profile (dict): Learner profile dict.
        topic   (str):  Topic name.

    Returns:
        dict: The topic sub-dict (initialised or existing).

    Example:
        topic_data = _ensure_topic(profile, "Sorting Algorithms")
        # topic_data → {"weak_areas": [], "strong_areas": []}
    """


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


def _detect_phase(
    profile: dict,
    topic:   str,
    current_date: date,
) -> tuple[str, str | None]:
    """
    Inspects learner profile array state to determine the current quiz phase.

    Phase detection order (evaluated top to bottom — first match wins):

        "pre_test"           comprehension is empty
        "blocked"            comprehension has 1 entry, notes_reviewed = False
        "post_test"          comprehension has 1 entry, notes_reviewed = True
        "schedule_pending"   retention has 1 entry, revision_dates[topic] empty
        "revision"           revision_dates[topic] exists, today matches pending date
        "no_quiz_due"        revision_dates[topic] exists, today does not match
        "series_complete"    all revision dates completed

    Args:
        profile (dict): Loaded learner profile.
        topic   (str):  Topic name being requested.
        current_date (date): ...

    Returns:
        tuple[str, str | None]:
            phase   — one of the phase strings above
            message — human-readable string for non-ok phases, None for ok phases

    Example:
        phase, msg = _detect_phase(profile, "Sorting Algorithms")
        # ("pre_test", None)
        # ("blocked", "Please complete your study notes before taking the post-test.")
        # ("no_quiz_due", "Your next revision is in 3 day(s), on 2025-05-07.")
    """

def _is_revision_already_done(profile: dict, topic: str, current_date: date) -> bool:
    """
    Checks if a retention (revision) quiz has already been completed today
    for the specific topic.
    """

# ─────────────────────────────────────────────────────────────────────────────
# PUBLIC ENTRY POINT
# ─────────────────────────────────────────────────────────────────────────────

def handle_quiz_request(
    student_id: str,
    course:     str,
    topic:      str,
    store:      Chroma,
    llm:        BaseChatModel,
    simulated_today: str | None = None,
) -> dict[str, Any]:
    """
    Parent orchestrator for the adaptive quiz pipeline.

    Loads the learner profile, detects the current phase, applies the
    notes_reviewed gate, generates the spaced repetition schedule when
    triggered, and delegates quiz generation to run_quiz_chain with the
    correct retrieval strategy.

    Returns a response dict in all cases — never raises to the caller.
    The caller inspects response["status"] to determine next action.

    Args:
        student_id (str):          Unique student identifier.
        course     (str):          Course name, e.g. "Computer Science".
        topic      (str):          Topic name, e.g. "Sorting Algorithms".
        store      (Chroma):       Initialised Chroma vector store.
        llm        (BaseChatModel):Initialised LangChain chat model.

    Returns:
        dict: Always contains "status" key. Possible shapes:

            Success:
                {
                    "status":     "ok",
                    "phase":      "pre_test | post_test | revision",
                    "quiz":       { ...10 questions... },
                    "saved_path": "data/quizzes/student_42_sorting_20250503.json"
                }

            Blocked (notes not reviewed):
                {
                    "status":  "blocked",
                    "message": "Please complete your study notes first."
                }

            Not due yet:
                {
                    "status":         "no_quiz_due",
                    "message":        "Your next revision is in 3 day(s)...",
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

    Example:
        result = handle_quiz_request(
            student_id = "student_42",
            course     = "Computer Science",
            topic      = "Sorting Algorithms",
            store      = chroma_store,
            llm        = ollama_llm,
        )

        if result["status"] == "ok":
            print(result["phase"])   # "pre_test"
            quiz = result["quiz"]    # 10 questions

        elif result["status"] == "blocked":
            print(result["message"])  # "Please read your notes first."

        elif result["status"] == "no_quiz_due":
            print(result["message"])  # "Next revision in 3 day(s)..."
    """