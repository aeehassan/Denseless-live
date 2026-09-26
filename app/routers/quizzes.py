from fastapi import APIRouter, Depends, HTTPException, status, Response, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from datetime import date, timezone, datetime
import time
import logging
from app.database import supabase
from uuid import UUID
from app.dependencies import get_current_user, get_llm
from app.agent.rag.ingestion.embeddings import get_embedding_model
from app.agent.rag.ingestion.vector_store import get_vector_store
from app.agent.rag.chains.eval_chain import run_eval_chain
from app.services.quiz_router import handle_quiz_request
from typing import List, Optional, Any, Dict
from app.schemas.quizzes import (
    TopicItem,
    CourseSidebarItem,
    QuizCard,
    TriggerQuizRequest,
    TopicQuizzesResponse,
    QuizQuestionPublic,
    GenerateQuizResponse,
    GradedQuestion,
    QuizSubmitRequest,
    QuizSubmitResponse,
    QuizFeedbackResponse,
)

logger = logging.getLogger(__name__)

templates = Jinja2Templates(directory="templates")
router = APIRouter(prefix="/quizzes", tags=["Quizzes"])

# ── Endpoints ────────────────────────────────────────────────────────────────


@router.get("/", response_class=HTMLResponse)
def quizzes_page(request: Request, current_user: dict = Depends(get_current_user)):
    """
    Renders the Quizzes / Study Topics page shell.
    Sidebar + cards data are loaded client-side via /quizzes/sidebar and /quizzes/{topic_id}/cards.
    """
    user_id = current_user["user_id"]

    try:
        profile_res = (
            supabase.table("learner_profiles")
            .select("learning_pace", "tokens_remaining")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
    except Exception as e:
        logger.error(f"Failed to fetch learner profile for user {user_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to load your profile due to a network connection issue.",
        )

    if not profile_res.data:
        raise HTTPException(status_code=404, detail="Learner profile not found.")

    profile = profile_res.data[0]

    return templates.TemplateResponse(
        request,
        "quizzes.html",
        {
            "request": request,
            "tokens_remaining": profile.get("tokens_remaining", 0),
            "learning_pace": profile.get("learning_pace"),
        },
    )


@router.get("/quiz-active", response_class=HTMLResponse)
def quiz_active_page(request: Request, current_user: dict = Depends(get_current_user)):
    """
    Renders the active quiz-taking screen shell. All quiz data is loaded
    client-side from sessionStorage (set by the quizzes.html Start Quiz flow).
    """
    return templates.TemplateResponse(request, "quiz-active.html", {})


@router.get("/quiz-feedback", response_class=HTMLResponse)
def quiz_feedback_page(
    request: Request, current_user: dict = Depends(get_current_user)
):
    """
    Renders the results/feedback screen shell.
    """
    return templates.TemplateResponse(request, "quiz-feedback.html", {})


@router.get("/sidebar", response_model=List[CourseSidebarItem])
def get_quiz_sidebar(current_user: dict = Depends(get_current_user)):
    """
    Returns a nested list of Courses -> Topics for the UI dropdown and sidebar.
    """
    user_id = current_user["user_id"]

    try:
        # ── 1. Fetch courses ──────────────────────────────────────────────────
        courses_res = (
            supabase.table("courses")
            .select("id, name")
            .eq("user_id", user_id)
            .execute()
        )
        courses = courses_res.data or []

        if not courses:
            return []

        # ── 2. Fetch ACTIVE topics ────────────────────────────────────────────
        topics_res = (
            supabase.table("topics")
            .select("id, course_id, title")
            .eq("user_id", user_id)
            .eq("status", "active")  # 🛡️ GUARDRAIL ENFORCED: The Pending State Pattern
            .execute()
        )
        topics = topics_res.data or []

    except Exception as e:
        logger.error(f"Failed to fetch sidebar data for user {user_id}: {e}")
        # 🛡️ GUARDRAIL ENFORCED: Network Fault Tolerance
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to load navigation data due to a network connection issue.",
        )

    # ── 3. Group topics by course_id ──────────────────────────────────────────
    sidebar_data = []
    for course in courses:
        course_topics = [
            TopicItem(id=t["id"], title=t["title"])
            for t in topics
            if t["course_id"] == course["id"]
        ]

        sidebar_data.append(
            CourseSidebarItem(
                id=course["id"], name=course["name"], topics=course_topics
            )
        )

    return sidebar_data


@router.get("/{topic_id}/cards", response_model=TopicQuizzesResponse)
def get_topic_quiz_cards(
    topic_id: UUID, current_user: dict = Depends(get_current_user)
):
    """
    Builds the UI state for the right-hand pane (Completed and Locked cards).
    """
    user_id = current_user["user_id"]

    try:
        # ── 1. Fetch ACTIVE Topic Title ───────────────────────────────────────
        topic_res = (
            supabase.table("topics")
            .select("title")
            .eq("id", str(topic_id))
            .eq("user_id", user_id)
            .eq("status", "active")  # 🛡️ GUARDRAIL ENFORCED: Pending State Pattern
            .execute()
        )
        if not topic_res.data:
            # Clarified error so frontend knows it might just be generating still
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Topic not found or is still generating.",
            )
        title = topic_res.data[0]["title"]

        # ── 2. Fetch Student Topic ID ─────────────────────────────────────────
        st_res = (
            supabase.table("student_topics")
            .select("id")
            .eq("topic_id", str(topic_id))
            .eq("user_id", user_id)
            .execute()
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Database error fetching topic metadata {topic_id}: {e}")
        # 🛡️ GUARDRAIL ENFORCED: Network Fault Tolerance
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to retrieve topic details due to a network connection issue.",
        )

    if not st_res.data:
        # No quizzes have been taken yet or no progress exists.
        return TopicQuizzesResponse(topic_title=title, cards=[])

    st_id = st_res.data[0]["id"]
    cards = []

    try:
        # ── 3. Fetch Completed Scores & Revision Gates ────────────────────────
        scores_res = (
            supabase.table("topic_scores")
            .select("*")
            .eq("student_topic_id", st_id)
            .order("attempt_number")
            .execute()
        )
        gates_res = (
            supabase.table("revision_gates")
            .select("*")
            .eq("student_topic_id", st_id)
            .order("gate_number")
            .execute()
        )
        # ── 3b. Fetch this user+topic's quizzes so we can recover quiz_id ─────
        # (topic_scores / revision_gates don't store quiz_id themselves)
        quizzes_res = (
            supabase.table("quizzes")
            .select("id, phase, created_at")
            .eq("user_id", user_id)
            .eq("topic_id", str(topic_id))
            .eq("status", "active")
            .order("created_at")
            .execute()
        )
    except Exception as e:
        logger.error(f"Database error fetching scores/gates for st_id {st_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to retrieve quiz progress.",
        )

    quizzes_data = quizzes_res.data or []

    # Comprehension: one pretest quiz, one posttest quiz per topic
    pretest_quiz_id = next(
        (q["id"] for q in quizzes_data if q.get("phase") == "pre_test"), None
    )
    posttest_quiz_id = next(
        (q["id"] for q in quizzes_data if q.get("phase") == "post_test"), None
    )

    # Retention: N revision quizzes, matched to gate_number in chronological order
    revision_quizzes = sorted(
        (q for q in quizzes_data if q.get("phase") not in ("pre_test", "post_test")),
        key=lambda q: q["created_at"],
    )
    revision_quiz_id_by_gate = {
        idx: q["id"] for idx, q in enumerate(revision_quizzes, start=1)
    }

    # ── 4. UI Mapping Logic ───────────────────────────────────────────────────
    quiz_counter = 1
    retention_scores = {}

    # Comprehension (Pre-Test / Post-Test)
    for score in scores_res.data or []:  # Defensive [] fallback added
        display_score = f"{score['score']:g} / 10"

        # -- Comprehension (Pre-Test & Post-Test) --
        if score["score_type"] == "comprehension":
            quiz_title = "Pre-Test" if score["attempt_number"] == 0 else "Post-Test"
            resolved_quiz_id = (
                pretest_quiz_id if score["attempt_number"] == 0 else posttest_quiz_id
            )

            cards.append(
                QuizCard(
                    id=f"completed_{score['id']}",
                    name=f"Quiz {quiz_counter}",
                    title=quiz_title,
                    status="completed",
                    score=display_score,
                    due_date=score["date"],
                    quiz_id=resolved_quiz_id,  # ← was score.get("quiz_id")
                )
            )
            quiz_counter += 1

        # -- Retention (Revisions) --
        elif score["score_type"] == "retention":
            retention_scores[score["attempt_number"]] = display_score

    # Merge Retention Scores with Gates
    for gate in gates_res.data or []:
        gate_number = gate["gate_number"]
        gate_score = retention_scores.get(gate_number)

        cards.append(
            QuizCard(
                id=gate["id"],
                name=f"Quiz {quiz_counter}",
                title=f"Revision {gate_number}",
                status=gate["status"],
                score=gate_score,
                due_date=gate["scheduled_date"],
                quiz_id=revision_quiz_id_by_gate.get(
                    gate_number
                ),  # ← was gate.get("quiz_id")
            )
        )
        quiz_counter += 1

    return TopicQuizzesResponse(topic_title=title, cards=cards)


@router.post("/{course_id}/{topic_id}/generate", response_model=GenerateQuizResponse)
def trigger_quiz_generation(
    course_id: UUID,
    topic_id: UUID,
    body: TriggerQuizRequest,  # 🛡️ GUARDRAIL: Frontend must pass a client-generated quiz_id
    response: Response,  # 🛡️ Injected for 200 OK retries
    current_user: dict = Depends(get_current_user),
):
    """
    The Universal 'Start Quiz' endpoint. Triggers generation, strips answers,
    and handles state routing.
    """
    user_id = current_user["user_id"]
    quiz_id_str = str(body.quiz_id)

    # ── 1. Idempotency Check (The Network Retry Guardrail) ────────────────────
    try:
        existing_quiz_res = (
            supabase.table("quizzes")
            .select("id, status, phase")
            .eq("id", quiz_id_str)
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )

        if existing_quiz_res.data:
            existing_quiz = existing_quiz_res.data[0]

            if existing_quiz["status"] == "pending":
                # 🛡️ GUARDRAIL: The LLM is still working on the first attempt!
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="This quiz is currently being generated. Please wait a moment.",
                )
            elif existing_quiz["status"] == "active":
                # 🛡️ GUARDRAIL: Safe Network Retry. The quiz was already generated.
                logger.info(
                    f"Idempotent retry caught for quiz {quiz_id_str}. Fetching existing questions."
                )

                # Fetch questions, strip answers, and return 200 OK
                db_questions_res = (
                    supabase.table("quiz_questions")
                    .select("id, level, question")
                    .eq("quiz_id", quiz_id_str)
                    .execute()
                )
                sanitized_questions = [
                    QuizQuestionPublic(
                        question_id=str(q["id"]),
                        level=q["level"],
                        question=q["question"],
                    )
                    for q in (db_questions_res.data or [])
                ]

                response.status_code = status.HTTP_200_OK
                return GenerateQuizResponse(
                    status="ok",
                    phase=existing_quiz["phase"],
                    quiz_id=quiz_id_str,
                    quiz=sanitized_questions,
                )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error checking idempotency for quiz {quiz_id_str}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service unavailable while verifying quiz state.",
        )

    # ── 2. Token Gate Check ───────────────────────────────────────────────────
    try:
        profile_resp = (
            supabase.table("learner_profiles")
            .select("tokens_remaining")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
    except Exception as e:
        logger.error(f"Network error verifying tokens for {user_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service unavailable while verifying account status.",
        )

    if not profile_resp.data:
        raise HTTPException(status_code=404, detail="Learner profile not found.")

    if (profile_resp.data[0].get("tokens_remaining") or 0) <= 0:
        return GenerateQuizResponse(
            status="error",
            message="You have no tokens remaining. Please upgrade your plan to generate quizzes.",
        )

    # ── 3. Delegate to Orchestrator ───────────────────────────────────────────
    embedder = get_embedding_model()
    store = get_vector_store(user_id, embedder)
    llm = get_llm()

    result = handle_quiz_request(
        user_id=user_id,
        quiz_id=quiz_id_str,  # 🛡️ Pass the client ID to the orchestrator
        course_id=str(course_id),
        topic_id=str(topic_id),
        store=store,
        llm=llm,
        # simulated_today="2026-08-14",
    )

    status_code = result.get("status")

    # 4. Handle non-generation states
    if status_code in ["blocked", "error"]:
        return GenerateQuizResponse(status=status_code, message=result.get("message"))

    if status_code in ["no_quiz_due", "series_complete"]:
        return GenerateQuizResponse(
            status=status_code,
            message=result.get("message"),
            next_quiz_date=result.get("next_quiz_date"),
        )

    # 5. Handle successful generation & Strip Answers
    if status_code == "ok":
        try:
            db_questions_res = (
                supabase.table("quiz_questions")
                .select("id, level, question")
                .eq("quiz_id", quiz_id_str)
                .execute()
            )
        except Exception as e:
            logger.error(
                f"Failed to fetch generated questions for quiz {quiz_id_str}: {e}"
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Quiz generated, but failed to load. Please refresh.",
            )

        sanitized_questions = [
            QuizQuestionPublic(
                question_id=str(q["id"]),
                level=q["level"],
                question=q["question"],
            )
            for q in (db_questions_res.data or [])
        ]

        return GenerateQuizResponse(
            status="ok",
            phase=result.get("phase"),
            quiz_id=quiz_id_str,
            quiz=sanitized_questions,
        )


@router.post("/{quiz_id}/submit", response_model=QuizSubmitResponse)
def submit_and_evaluate_quiz(
    quiz_id: UUID,
    body: QuizSubmitRequest,
    response: Response,  # 🛡️ Injected for 200 OK retries
    current_user: dict = Depends(get_current_user),
):
    """
    Receives the student's quiz answers, saves them to the DB, and triggers
    the evaluation chain to grade them and update the learner profile.
    """
    user_id = current_user["user_id"]
    quiz_id_str = str(quiz_id)

    try:
        # ── 1. Idempotency Check: Has this quiz already been graded? ───────────
        # Check if any question in this quiz already has a non-null score
        existing_graded_res = (
            supabase.table("quiz_questions")
            .select(
                "id, score, student_answer, model_answer, explanation, level, question"
            )
            .eq("quiz_id", quiz_id_str)
            .not_.is_("score", "null")
            .execute()
        )

        if existing_graded_res.data and len(existing_graded_res.data) > 0:
            # 🛡️ GUARDRAIL ENFORCED: Safe Network Retry
            logger.info(
                f"Idempotent retry caught for quiz submission {quiz_id_str}. Returning cached grades."
            )

            graded_questions = existing_graded_res.data
            total_score = sum(q.get("score", 0) for q in graded_questions)

            formatted_questions = [
                GradedQuestion(
                    question_id=UUID(q["id"]),
                    level=q.get("level", "surface"),
                    question=q.get("question", ""),
                    student_answer=q.get("student_answer", ""),
                    model_answer=q.get("model_answer", ""),
                    score=q.get("score", 0.0),
                    explanation=q.get("explanation", ""),
                )
                for q in graded_questions
            ]

            response.status_code = status.HTTP_200_OK
            return QuizSubmitResponse(
                status="ok",
                total_score=total_score,
                feedback="Quiz already graded (Retrieved from cached history).",
                questions=formatted_questions,
            )

        # ── 2. Token Gate ─────────────────────────────────────────────────────
        profile_res = (
            supabase.table("learner_profiles")
            .select("tokens_remaining")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )

        # ── 3. Verify Ownership & Fetch Topic ─────────────────────────────────
        quiz_res = (
            supabase.table("quizzes")
            .select("topic_id")
            .eq("id", quiz_id_str)
            .eq("user_id", user_id)
            .execute()
        )
        if not quiz_res.data:
            raise HTTPException(
                status_code=404, detail="Quiz not found or unauthorized."
            )

        topic_id = quiz_res.data[0]["topic_id"]
        topic_res = (
            supabase.table("topics").select("title").eq("id", topic_id).execute()
        )

        # ── 4. Bulk Update Setup ──────────────────────────────────────────────
        questions_res = (
            supabase.table("quiz_questions")
            .select("*")
            .eq("quiz_id", quiz_id_str)
            .execute()
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Network error preparing quiz submission for {quiz_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Connection lost. Please try submitting again.",
        )

    if not profile_res.data or (profile_res.data[0].get("tokens_remaining") or 0) <= 0:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="Insufficient tokens to evaluate this quiz. Please upgrade.",
        )

    if not topic_res.data:
        raise HTTPException(status_code=404, detail="Associated topic not found.")
    topic_title = topic_res.data[0]["title"]

    db_questions = {str(q["id"]): q for q in questions_res.data}
    update_payload = []

    for ans in body.answers:
        q_id_str = str(ans.question_id)
        if q_id_str in db_questions:
            updated_q = db_questions[q_id_str].copy()
            updated_q["student_answer"] = ans.student_answer
            update_payload.append(updated_q)

    if not update_payload:
        raise HTTPException(
            status_code=400, detail="No valid answers provided for this quiz."
        )

    # Write all answers back to Supabase safely
    try:
        supabase.table("quiz_questions").upsert(update_payload).execute()
    except Exception as e:
        logger.error(
            f"Phantom write risk: Failed acknowledging answer upsert for quiz {quiz_id}: {e}"
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Network error while saving answers. Your progress is safe; please click submit again to grade.",
        )

    # ── 5. Trigger Eval Chain ─────────────────────────────────────────────────
    llm = get_llm()

    try:
        eval_response = run_eval_chain(
            student_id=user_id,
            topic=topic_title,
            quiz_phase=body.quiz_phase,
            quiz_id=quiz_id_str,
            llm=llm,
        )
        # supabase.table("topics").update({"pretest_completed": True}).eq(
        #     "id", str(topic_id)
        # ).eq("user_id", user_id).execute()
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Evaluation failed: {str(e)}",
        )

    # ── 6. Format and Return Response ─────────────────────────────────────────
    graded_quiz = eval_response.content
    graded_questions = graded_quiz.get("questions", [])

    total_score = sum(q.get("score", 0) for q in graded_questions)

    formatted_questions = [
        GradedQuestion(
            question_id=UUID(q.get("_db_id")),
            level=q.get("level", "surface"),
            question=q.get("question", ""),
            student_answer=q.get("student_answer", ""),
            model_answer=q.get("model_answer", ""),
            score=q.get("score", 0.0),
            explanation=q.get("explanation", ""),
        )
        for q in graded_questions
    ]

    return QuizSubmitResponse(
        status="ok",
        total_score=total_score,
        feedback=graded_quiz.get("feedback", "No feedback generated."),
        questions=formatted_questions,
    )


@router.get("/{quiz_id}/feedback", response_model=QuizFeedbackResponse)
def get_quiz_feedback(quiz_id: UUID, current_user: dict = Depends(get_current_user)):
    """
    Retrieves the graded questions, feedback and score for a previously completed quiz.
    Does not trigger any LLM chains.
    """
    user_id = current_user["user_id"]
    quiz_id_str = str(quiz_id)

    try:
        # ── 1. Verify the user owns an ACTIVE quiz ─────────────────────────────
        # 🛡️ GUARDRAIL ENFORCED: Pending State Pattern
        quiz_res = (
            supabase.table("quizzes")
            .select("id, feedback, status")
            .eq("id", quiz_id_str)
            .eq("user_id", user_id)
            .execute()
        )
        if not quiz_res.data:
            raise HTTPException(
                status_code=404, detail="Quiz not found or unauthorized."
            )

        if quiz_res.data[0].get("status") == "pending":
            raise HTTPException(
                status_code=404,
                detail="Quiz not found, still generating, or unauthorized.",
            )

        saved_feedback = (
            quiz_res.data[0].get("feedback")
            or "Review your detailed question explanations below."
        )

        # ── 2. Fetch all questions for this quiz ──────────────────────────────
        q_res = (
            supabase.table("quiz_questions")
            .select("*")
            .eq("quiz_id", quiz_id_str)
            .execute()
        )
        db_questions = q_res.data or []

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Database error fetching feedback for quiz {quiz_id}: {e}")
        # 🛡️ GUARDRAIL ENFORCED: Network Fault Tolerance
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to retrieve quiz feedback due to a database connection issue.",
        )

    if not db_questions:
        raise HTTPException(status_code=404, detail="No questions found for this quiz.")

    # ── 3. Check if the quiz has actually been graded yet ─────────────────────
    if db_questions[0].get("score") is None:
        raise HTTPException(
            status_code=400, detail="This quiz has not been submitted or graded yet."
        )

    # ── 4. Map the data and calculate the total score ─────────────────────────
    formatted_questions = []
    total_score = 0.0

    for q in db_questions:
        score = q.get("score") or 0.0
        total_score += score

        formatted_questions.append(
            GradedQuestion(
                question_id=UUID(str(q["id"])),
                level=q.get("level") or "surface",
                question=q.get("question") or "",
                student_answer=q.get("student_answer") or "",
                model_answer=q.get("model_answer") or "",
                score=score,
                explanation=q.get("explanation") or "",
            )
        )

    return QuizFeedbackResponse(
        status="ok",
        total_score=total_score,
        feedback=saved_feedback,
        questions=formatted_questions,
    )
