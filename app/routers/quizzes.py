from fastapi import APIRouter, Depends, HTTPException, status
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
    TopicQuizzesResponse,
    QuizQuestionPublic,
    GenerateQuizResponse,
    GradedQuestion,
    QuizSubmitRequest,
    QuizSubmitResponse,
    QuizFeedbackResponse
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/quizzes", tags=["Quizzes"])

# ── Endpoints ────────────────────────────────────────────────────────────────

@router.get("/sidebar", response_model=List[CourseSidebarItem])
def get_quiz_sidebar(current_user: dict = Depends(get_current_user)):
    """
    Returns a nested list of Courses -> Topics for the UI dropdown and sidebar.
    """
    user_id = current_user["user_id"]

    try:
        # 1. Fetch courses
        courses_res = supabase.table("courses").select("id, name").eq("user_id", user_id).execute()
        courses = courses_res.data

        if not courses:
            return []

        # 2. Fetch all topics for this user
        topics_res = supabase.table("topics").select("id, course_id, title").eq("user_id", user_id).execute()
        topics = topics_res.data
    except Exception as e:
        logger.error(f"Failed to fetch sidebar data for user {user_id}: {e}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Unable to load navigation data.")

    # 3. Group topics by course_id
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
        # 1. Fetch Topic Title
        topic_res = supabase.table("topics").select("title").eq("id", str(topic_id)).eq("user_id", user_id).execute()
        if not topic_res.data:
            raise HTTPException(status_code=404, detail="Topic not found")
        title = topic_res.data[0]["title"]

        # 2. Fetch Student Topic ID
        st_res = supabase.table("student_topics").select("id").eq("topic_id", str(topic_id)).eq("user_id", user_id).execute()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Database error fetching topic metadata {topic_id}: {e}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Unable to retrieve topic details.")
    
    if not st_res.data:
        # Notes quizzes have been taken yet or no progress exists.
        return TopicQuizzesResponse(topic_title=title, cards=[])

    st_id = st_res.data[0]["id"]
    cards = []

    try:
        # 3. Fetch Completed Scores
        scores_res = supabase.table("topic_scores").select("*").eq("student_topic_id", st_id).order("attempt_number").execute()
        
        # 4. Fetch Revision Gates
        gates_res = supabase.table("revision_gates").select("*").eq("student_topic_id", st_id).order("gate_number").execute()
    except Exception as e:
        logger.error(f"Database error fetching scores/gates for st_id {st_id}: {e}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Unable to retrieve quiz progress.")

    # Temporary storage to map retention scores to their revision gates
    quiz_counter = 1
    retention_scores = {}

    for score in scores_res.data:
        display_score = f"{score['score']:g} / 10"

        # -- Comprehension (Pre-Test & Post-Test) --
        if score["score_type"] == "comprehension":
            quiz_title = "Pre-Test" if score["attempt_number"] == 0 else "Post-Test"
            
            cards.append(
                QuizCard(
                    id=f"completed_{score['id']}",
                    name=f"Quiz {quiz_counter}",
                    title=quiz_title,
                    status="completed",
                    score=display_score,
                    due_date=score["date"], 
                )
            )
            quiz_counter += 1
        
        # -- Retention (Revisions) --
        elif score["score_type"] == "retention":
            retention_scores[score["attempt_number"]] = display_score

    # Merge Retention Scores with Gates
    for gate in gates_res.data:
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
            )
        )
        quiz_counter += 1

    return TopicQuizzesResponse(topic_title=title, cards=cards)


@router.post("/{course_id}/{topic_id}/generate", response_model=GenerateQuizResponse)
def trigger_quiz_generation(
    course_id: UUID, topic_id: UUID, current_user: dict = Depends(get_current_user)
):
    """
    The Universal 'Start Quiz' endpoint. Triggers generation, strips answers,
    and handles state routing.
    """
    user_id = current_user["user_id"]

    try:
        # ── Token Gate Check ──────────────────────────────────────────────────────
        profile_resp = supabase.table("learner_profiles").select("tokens_remaining").eq("user_id", user_id).limit(1).execute()
    except Exception as e:
        logger.error(f"Network error verifying tokens for {user_id}: {e}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service unavailable while verifying account status.")

    if not profile_resp.data:
        raise HTTPException(status_code=404, detail="Learner profile not found.")

    if (profile_resp.data[0].get("tokens_remaining") or 0) <= 0:
        return GenerateQuizResponse(
            status="error",
            message="You have no tokens remaining. Please upgrade your plan to generate quizzes.",
        )

    embedder = get_embedding_model()
    store = get_vector_store(user_id, embedder)
    llm = get_llm()

    # 1. Delegate to the orchestrator (Assuming this has internal error handling)
    result = handle_quiz_request(
        user_id=user_id,
        course_id=str(course_id),
        topic_id=str(topic_id),
        store=store,
        llm=llm,
    )

    status_code = result.get("status")

    # 2. Handle non-generation states
    if status_code in ["blocked", "error"]:
        return GenerateQuizResponse(status=status_code, message=result.get("message"))

    if status_code in ["no_quiz_due", "series_complete"]:
        return GenerateQuizResponse(
            status=status_code,
            message=result.get("message"),
            next_quiz_date=result.get("next_quiz_date"),
        )

    # 3. Handle successful generation & Strip Answers
    if status_code == "ok":
        quiz_id_str = result.get("quiz_id")

        try:
            db_questions_res = supabase.table("quiz_questions").select("id, level, question").eq("quiz_id", quiz_id_str).execute()
        except Exception as e:
            logger.error(f"Failed to fetch generated questions for quiz {quiz_id_str}: {e}")
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Quiz generated, but failed to load. Please refresh.")

        db_questions = db_questions_res.data or []
        sanitized_questions = []

        for q in db_questions:
            sanitized_questions.append(
                QuizQuestionPublic(
                    question_id=str(q["id"]),
                    level=q["level"],
                    question=q["question"],
                )
            )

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
    current_user: dict = Depends(get_current_user),
):
    """
    Receives the student's quiz answers, saves them to the DB, and triggers
    the evaluation chain to grade them and update the learner profile.
    """
    user_id = current_user["user_id"]

    try:
        # ── 1. Token Gate ─────────────────────────────────────────────────────────
        profile_res = supabase.table("learner_profiles").select("tokens_remaining").eq("user_id", user_id).limit(1).execute()
        
        # ── 2. Verify Ownership & Fetch Topic ─────────────────────────────────────
        quiz_res = supabase.table("quizzes").select("topic_id").eq("id", str(quiz_id)).eq("user_id", user_id).execute()
        if not quiz_res.data:
            raise HTTPException(status_code=404, detail="Quiz not found or unauthorized.")

        topic_id = quiz_res.data[0]["topic_id"]
        topic_res = supabase.table("topics").select("title").eq("id", topic_id).execute()
        
        # ── 3. Bulk Update Setup ────────────────────────────────────────
        questions_res = supabase.table("quiz_questions").select("*").eq("quiz_id", str(quiz_id)).execute()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Network error preparing quiz submission for {quiz_id}: {e}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Connection lost. Please try submitting again.")

    if not profile_res.data or (profile_res.data[0].get("tokens_remaining") or 0) <= 0:
        raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail="Insufficient tokens to evaluate this quiz. Please upgrade.")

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
        raise HTTPException(status_code=400, detail="No valid answers provided for this quiz.")

    # Write all answers back to Supabase safely
    try:
        supabase.table("quiz_questions").upsert(update_payload).execute()
    except Exception as e:
        # Phantom write catch: The answers might be saved, but the connection timed out.
        logger.error(f"Phantom write risk: Failed acknowledging answer upsert for quiz {quiz_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Network error while saving answers. Your progress is safe; please click submit again to grade."
        )

    # ── 4. Trigger Eval Chain ─────────────────────────────────────────────────
    llm = get_llm()

    try:
        eval_response = run_eval_chain(
            student_id=user_id,
            topic=topic_title,
            quiz_phase=body.quiz_phase,
            quiz_id=str(quiz_id),
            llm=llm,
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Evaluation failed: {str(e)}",
        )

    # ── 5. Format and Return Response ─────────────────────────────────────────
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

    try:
        # 1. Verify the user owns this quiz
        quiz_res = supabase.table("quizzes").select("id, feedback").eq("id", str(quiz_id)).eq("user_id", user_id).execute()
        if not quiz_res.data:
            raise HTTPException(status_code=404, detail="Quiz not found or unauthorized.")

        saved_feedback = quiz_res.data[0].get("feedback") or "Review your detailed question explanations below."

        # 2. Fetch all questions for this quiz
        q_res = supabase.table("quiz_questions").select("*").eq("quiz_id", str(quiz_id)).execute()
        db_questions = q_res.data or []
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Database error fetching feedback for quiz {quiz_id}: {e}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Unable to retrieve quiz feedback at this time.")

    if not db_questions:
        raise HTTPException(status_code=404, detail="No questions found for this quiz.")

    # 3. Check if the quiz has actually been graded yet
    if db_questions[0].get("score") is None:
        raise HTTPException(status_code=400, detail="This quiz has not been submitted or graded yet.")

    # 4. Map the data and calculate the total score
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
                explanation=q.get("explanation") or ""
            )
        )

    return QuizFeedbackResponse(
        status="ok",
        total_score=total_score,
        feedback=saved_feedback,
        questions=formatted_questions
    )