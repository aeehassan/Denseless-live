from fastapi import APIRouter, Depends, HTTPException, status
from datetime import date, timezone, datetime
import time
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

router = APIRouter(prefix="/quizzes", tags=["Quizzes"])

# ── Endpoints ────────────────────────────────────────────────────────────────


@router.get("/sidebar", response_model=List[CourseSidebarItem])
def get_quiz_sidebar(current_user: dict = Depends(get_current_user)):
    """
    Returns a nested list of Courses -> Topics for the UI dropdown and sidebar.
    """
    user_id = current_user["user_id"]

    # 1. Fetch courses
    courses_res = (
        supabase.table("courses").select("id, name").eq("user_id", user_id).execute()
    )
    courses = courses_res.data

    if not courses:
        return []

    # 2. Fetch all topics for this user
    topics_res = (
        supabase.table("topics")
        .select("id, course_id, title")
        .eq("user_id", user_id)
        .execute()
    )
    topics = topics_res.data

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

    # 1. Fetch Topic Title
    topic_res = (
        supabase.table("topics")
        .select("title")
        .eq("id", str(topic_id))
        .eq("user_id", user_id)
        .execute()
    )
    if not topic_res.data:
        raise HTTPException(status_code=404, detail="Topic not found")
    title = topic_res.data[0]["title"]

    # 2. Fetch Student Topic ID
    st_res = (
        supabase.table("student_topics")
        .select("id")
        .eq("topic_id", str(topic_id))
        .eq("user_id", user_id)
        .execute()
    )
    
    if not st_res.data:
        # Notes quizzes have been taken yet or no progress exists.
        # Return an empty list of cards so the frontend can show a clean empty state.
        return TopicQuizzesResponse(
            topic_title=title,
            cards=[]
        )

    st_id = st_res.data[0]["id"]
    cards = []

    # 3. Fetch Completed Scores
    scores_res = (
        supabase.table("topic_scores")
        .select("*")
        .eq("student_topic_id", st_id)
        .order("attempt_number")
        .execute()
    )
    
    # Temporary storage to map retention scores to their revision gates
    # Initialize the sequential counter right before the loop
    quiz_counter = 1
    retention_scores = {}

    for score in scores_res.data:
        # Format the score nicely (e.g., drops trailing zeros like 4.0 -> 4)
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
                    due_date=score["date"], # The previously omitted date is now mapped!
                )
            )
            quiz_counter += 1
        
        # -- Retention (Revisions) --
        elif score["score_type"] == "retention":
            # Save it to our dictionary using the attempt number as the key
            retention_scores[score["attempt_number"]] = display_score

    # 4. Fetch Revision Gates & Merge Retention Scores
    gates_res = (
        supabase.table("revision_gates")
        .select("*")
        .eq("student_topic_id", st_id)
        .order("gate_number")
        .execute()
    )
    
    for gate in gates_res.data:
        gate_number = gate["gate_number"]
        
        # Check if we have a recorded score for this specific revision gate
        gate_score = retention_scores.get(gate_number)
        
        cards.append(
            QuizCard(
                id=gate["id"],
                name=f"Quiz {quiz_counter}",        # <-- NEW
                title=f"Revision {gate_number}",
                status=gate["status"],
                score=gate_score,                   # Will be Null if it is locked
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

    # ── Token Gate Check ──────────────────────────────────────────────────────
    profile_resp = (
        supabase.table("learner_profiles")
        .select("tokens_remaining")
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )

    if not profile_resp.data:
        raise HTTPException(status_code=404, detail="Learner profile not found.")

    if (profile_resp.data[0].get("tokens_remaining") or 0) <= 0:
        return GenerateQuizResponse(
            status="error",
            message="You have no tokens remaining. Please upgrade your plan to generate quizzes.",
        )
    # ──────────────────────────────────────────────────────────────────────────

    embedder = get_embedding_model()
    store = get_vector_store(user_id, embedder)
    llm = get_llm()

    # 1. Delegate to the orchestrator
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
        # We can return 200 with the status for the frontend traffic cop to handle,
        # or raise HTTPExceptions. Using the 200 JSON traffic cop pattern as discussed:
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

        # --- THE FIX: Fetch the actual saved rows directly from the database ---
        # By querying the DB with the new quiz_id, we bypass the LLM's raw output
        # completely and guarantee we retrieve the Supabase-generated UUIDs.
        db_questions_res = (
            supabase.table("quiz_questions")
            .select("id, level, question")
            .eq("quiz_id", quiz_id_str)
            .execute()
        )

        db_questions = db_questions_res.data or []
        sanitized_questions = []

        # Iterate over the database rows instead of the LLM dictionary
        for q in db_questions:
            sanitized_questions.append(
                QuizQuestionPublic(
                    question_id=str(q["id"]),
                    level=q["level"],
                    question=q["question"],
                    # Model answers and explanations are naturally stripped
                    # because we excluded them in the .select() above!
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

    # ── 1. Token Gate ─────────────────────────────────────────────────────────
    # Grading 10 questions + feedback is token-intensive. Check balance first.
    profile_res = (
        supabase.table("learner_profiles")
        .select("tokens_remaining")
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    if not profile_res.data or (profile_res.data[0].get("tokens_remaining") or 0) <= 0:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="Insufficient tokens to evaluate this quiz. Please upgrade.",
        )

    # ── 2. Verify Ownership & Fetch Topic ─────────────────────────────────────
    quiz_res = (
        supabase.table("quizzes")
        .select("topic_id")
        .eq("id", str(quiz_id))
        .eq("user_id", user_id)
        .execute()
    )
    if not quiz_res.data:
        raise HTTPException(status_code=404, detail="Quiz not found or unauthorized.")

    topic_id = quiz_res.data[0]["topic_id"]

    topic_res = supabase.table("topics").select("title").eq("id", topic_id).execute()
    if not topic_res.data:
        raise HTTPException(status_code=404, detail="Associated topic not found.")
    topic_title = topic_res.data[0]["title"]

    # ── 3. Bulk Update Student Answers ────────────────────────────────────────
    # Fetch existing questions to get their current state
    questions_res = (
        supabase.table("quiz_questions")
        .select("*")
        .eq("quiz_id", str(quiz_id))
        .execute()
    )
    db_questions = {str(q["id"]): q for q in questions_res.data}

    update_payload = []
    for ans in body.answers:
        q_id_str = str(ans.question_id)
        if q_id_str in db_questions:
            # Create a copy of the existing row and add the student's answer
            updated_q = db_questions[q_id_str].copy()
            updated_q["student_answer"] = ans.student_answer
            update_payload.append(updated_q)

    if not update_payload:
        raise HTTPException(
            status_code=400,
            detail="No valid answers provided for this quiz.",
        )

    # Write all answers back to Supabase in one single efficient request
    supabase.table("quiz_questions").upsert(update_payload).execute()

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
        # If the LLM times out or fails, the student answers are still saved in step 3.
        # They can simply click "Submit" again to retry grading.
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Evaluation failed: {str(e)}",
        )

    # ── 5. Format and Return Response ─────────────────────────────────────────
    graded_quiz = eval_response.content
    graded_questions = graded_quiz.get("questions", [])

    # Calculate the final score safely
    total_score = sum(q.get("score", 0) for q in graded_questions)

    # Map the output to our strict Pydantic response model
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

    # 1. Verify the user owns this quiz
    quiz_res = supabase.table("quizzes").select("id, feedback").eq("id", str(quiz_id)).eq("user_id", user_id).execute()
    if not quiz_res.data:
        raise HTTPException(status_code=404, detail="Quiz not found or unauthorized.")

    # Extract the saved feedback (or fallback if it's an older quiz)
    saved_feedback = quiz_res.data[0].get("feedback") or "Review your detailed question explanations below."

    # 2. Fetch all questions for this quiz
    q_res = supabase.table("quiz_questions").select("*").eq("quiz_id", str(quiz_id)).execute()
    db_questions = q_res.data or []

    if not db_questions:
        raise HTTPException(status_code=404, detail="No questions found for this quiz.")

    # 3. Check if the quiz has actually been graded yet
    # If the first question has a null/None score, it means they generated it but never submitted it.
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