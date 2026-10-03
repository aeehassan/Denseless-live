"""
eval_chain.py
─────────────────────────────────────────────────────────────────────────────
Evaluation chain for CogniLearn.

Grades a submitted quiz against rubric-style marking schemes, classifies
section mastery using the weakest-link rule, generates personalised session
feedback, and updates the learner profile.

All IO is against Supabase — no local files.

Read path:
    quizzes       → resolves topic_id
    quiz_questions → loads questions with student_answers pre-filled by router

Write path:
    quiz_questions  → score + explanation per question
    student_topics  → weak_areas + strong_areas (upserted)
    topic_scores    → new score row (comprehension or retention by quiz_phase)
    revision_gates  → today's gate marked completed with session feedback

Does NOT touch the vector store.

⚠ Schema note:
    quiz_questions has no `section` column. The chain defaults missing sections
    to "" — all questions fall under one implicit section for weakest-link
    classification. Add `section text` to quiz_questions to restore full
    section-level granularity.
"""

import json
import time
import logging
from datetime import date, datetime
from typing import Any

from json_repair import repair_json
from langchain_core.language_models import BaseChatModel
from langchain_core.output_parsers import JsonOutputParser
from langchain_core.prompts import ChatPromptTemplate

from app.database import supabase
from app.services.token_service import token_guard

logging.basicConfig(level=logging.INFO)


# ─────────────────────────────────────────────────────────────────────────────
# MODULE-LEVEL CONFIG
# ─────────────────────────────────────────────────────────────────────────────

USE_GEMINI: bool = True # False → local Ollama, no delays, retry loop runs once
# True  → Gemini API, inter-call delays + RPM backoff active

_REQUEST_DELAY_SECONDS = 5
_RPM_BACKOFF_SECONDS = [5, 15, 45]
_MAX_RATE_LIMIT_RETRIES = 3

PASS_THRESHOLD = 0.7


# ─────────────────────────────────────────────────────────────────────────────
# CUSTOM EXCEPTION
# ─────────────────────────────────────────────────────────────────────────────


class RateLimitExhaustedError(RuntimeError):
    """
    Raised when all rate-limit retries are exhausted.

    Attributes:
        kind (str): "rpm" if requests-per-minute limit hit,
                    "rpd" if daily quota exceeded.
    """

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind  # "rpm" | "rpd"


# ─────────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────────


class _SyntheticResponse:
    """
    Wraps eval_chain output for token_guard compatibility.

    token_guard reads usage_metadata to deduct from the student's token budget.

    Attributes:
        content        (dict): Fully graded quiz dict.
        usage_metadata (dict): Accumulated token counts across all LLM calls.
    """

    def __init__(self, content: dict, usage_metadata: dict):
        self.content = content
        self.usage_metadata = usage_metadata


def _classify_rate_error(e: Exception) -> str:
    """
    Classifies a rate-limit exception by inspecting its message string.

    Args:
        e: The caught exception.

    Returns:
        "rpd"   — daily quota exceeded ("daily" or "quota" in message).
        "rpm"   — requests-per-minute limit hit ("429", "rate", or
                  "resource_exhausted" in message).
        "other" — unrecognised error type.
    """
    msg = str(e).lower()
    if "daily" in msg or "quota" in msg:
        return "rpd"
    if "429" in msg or "rate" in msg or "resource_exhausted" in msg:
        return "rpm"
    return "other"


def _accumulate_tokens(base: dict, new: dict) -> dict:
    """
    Merges two usage_metadata dicts by summing matching token count keys.

    Args:
        base: Running total accumulated from previous LLM calls.
        new:  Token counts returned from the latest LLM call.

    Returns:
        Dict with summed token counts across both inputs.

    Example:
        >>> _accumulate_tokens(
        ...     {"input_tokens": 300, "output_tokens": 120},
        ...     {"input_tokens": 210, "output_tokens": 85},
        ... )
        {"input_tokens": 510, "output_tokens": 205}
    """
    result = dict(base)
    for key, value in new.items():
        if not isinstance(value, int):  # skip nested dicts like input_token_details
            continue
        result[key] = result.get(key, 0) + value
    return result


# ─────────────────────────────────────────────────────────────────────────────
# SUPABASE READ / WRITE HELPERS
# ─────────────────────────────────────────────────────────────────────────────


def _load_quiz_from_supabase(quiz_id: str) -> tuple[dict, str]:
    """
    Loads a quiz and its questions from Supabase.

    Reconstructs the internal quiz dict format used throughout the chain.
    Each question carries a `_db_id` field (the quiz_questions UUID) so
    _update_questions_in_supabase can UPDATE the right rows after grading.

    Args:
        quiz_id: UUID of the quizzes row.

    Returns:
        Tuple of (quiz_dict, topic_id_str).
        quiz_dict keys: "questions" (list of question dicts).
        topic_id_str:   UUID from quizzes.topic_id — used for profile updates.

    Raises:
        ValueError:   If the quiz or its questions are not found.
        RuntimeError: If the Supabase query fails.

    Example:
        quiz, topic_id = _load_quiz_from_supabase("3f2a1b4c-...")
        quiz["questions"][0]["student_answer"]  # filled by router
    """
    try:
        # ── Load quiz row ─────────────────────────────────────────────────────
        quiz_row = (
            supabase.table("quizzes")
            .select("id, topic_id")
            .eq("id", quiz_id)
            .single()
            .execute()
        )

        if not quiz_row.data:
            raise ValueError(
                f"Quiz '{quiz_id}' not found in quizzes table."
            )

        topic_id: str = quiz_row.data["topic_id"]

        # ── Load questions ────────────────────────────────────────────────────
        questions_result = (
            supabase.table("quiz_questions")
            .select("*")
            .eq("quiz_id", quiz_id)
            .execute()
        )

        if not questions_result.data:
            raise ValueError(
                f"No questions found for quiz '{quiz_id}' in quiz_questions table."
            )

        # Map DB rows → internal question dicts.
        # _db_id carries the row UUID for targeted UPDATE after grading.
        # section defaults to "" — see module docstring note.
        questions = [
            {
                "_db_id":         row["id"],
                "level":          row["level"],
                "question":       row["question"],
                "model_answer":   row["model_answer"],
                "student_answer": row.get("student_answer") or "",
                "score":          row.get("score"),
                "explanation":    row.get("explanation"),
                "source_pages":   row.get("source_pages", []),
                "section":        row.get("section", ""),
            }
            for row in questions_result.data
        ]

        print(
            f"[eval_chain] Quiz loaded from Supabase — "
            f"{len(questions)} question(s)."
        )
        return {"questions": questions}, topic_id

    except Exception as e:
        raise RuntimeError(
            f"Failed to load quiz '{quiz_id}' from Supabase. Error: {e}"
        ) from e


def _update_questions_in_supabase(questions: list[dict]) -> None:
    """
    Writes score and explanation back to each quiz_questions row.

    Uses the `_db_id` field populated by _load_quiz_from_supabase to
    target the correct row. Called once after all questions are graded.

    Args:
        questions: Graded question dicts (score and explanation populated).

    Raises:
        RuntimeError: If any individual question update fails.
    """
    for i, q in enumerate(questions):
        try:
            supabase.table("quiz_questions").update(
                {
                    "score":       q["score"],
                    "explanation": q["explanation"],
                }
            ).eq("id", q["_db_id"]).execute()
        except Exception as e:
            raise RuntimeError(
                f"Failed to update quiz_questions row for question index {i} "
                f"(id: {q['_db_id']}). Error: {e}"
            ) from e

    print(f"[eval_chain] {len(questions)} question(s) updated in Supabase.")


def _update_profile_in_supabase(
    student_id: str,
    topic_id: str,
    new_weak_sections: set,
    new_strong_sections: set,
    quiz_phase: str,
    total_score: float,
    # session_feedback: str,
    today: str,
) -> None:
    """
    Writes all learner profile updates to Supabase after a quiz is graded.

    Three writes:
        1. student_topics — upsert weak_areas + strong_areas for this topic.
        2. topic_scores   — insert a new score row routed by quiz_phase.
        3. revision_gates — mark today's gate completed with feedback
                            (only if a locked gate exists for today).

    Args:
        student_id:          UUID of the student.
        topic_id:            UUID of the topic (from quizzes row).
        new_weak_sections:   Section names that failed weakest-link.
        new_strong_sections: Section names that passed weakest-link.
        quiz_phase:          "pre_test" | "post_test" | "revision"
        total_score:         Sum of all question scores (float, max 10.0).
        session_feedback:    Five-sentence feedback string from the LLM.
        today:               ISO date string "YYYY-MM-DD".

    Raises:
        RuntimeError: If any Supabase write fails.
    """
    try:
        # ── 1 — Upsert student_topics ─────────────────────────────────────────
        st_result = (
            supabase.table("student_topics")
            .upsert(
                {
                    "user_id":       student_id,
                    "topic_id":      topic_id,
                    "weak_areas":    list(new_weak_sections),
                    "strong_areas":  list(new_strong_sections),
                    "updated_at":    datetime.utcnow().isoformat(),
                },
                on_conflict="user_id,topic_id",
            )
            .select() # <-- FIX 1: Explicitly demand the row back
            .execute()
        )

        if not st_result or not st_result.data:
            raise RuntimeError(
                f"student_topics upsert returned no data for student '{student_id}', "
                f"topic '{topic_id}'."
            )

        student_topic_id: str = st_result.data[0]["id"]
        print(
            f"[eval_chain] student_topics updated — "
            f"strong: {new_strong_sections} | weak: {new_weak_sections}"
        )

        # ── 2 — Insert topic_scores ───────────────────────────────────────────
        if quiz_phase == "pre_test":
            supabase.table("topic_scores").insert(
                {
                    "student_topic_id": student_topic_id,
                    "score_type":       "comprehension",
                    "attempt_number":   0,
                    "score":            total_score,
                    "date":             today,
                }
            ).execute()
            print(f"[eval_chain] Pre-test score → comprehension (attempt 0).")

        elif quiz_phase == "post_test":
            supabase.table("topic_scores").insert(
                [
                    {
                        "student_topic_id": student_topic_id,
                        "score_type":       "comprehension",
                        "attempt_number":   1,
                        "score":            total_score,
                        "date":             today,
                    },
                ]
            ).execute()
            print(
                f"[eval_chain] Post-test score → "
                f"comprehension (attempt 1)"
            )

        elif quiz_phase == "revision":
            count_result = (
                supabase.table("topic_scores")
                .select("id", count="exact")
                .eq("student_topic_id", student_topic_id)
                .eq("score_type", "retention")
                .execute()
            )
            # Add +1 so the very first revision correctly starts at attempt 1
            retention_attempt = (count_result.count or 0) + 1

            supabase.table("topic_scores").insert(
                {
                    "student_topic_id": student_topic_id,
                    "score_type":       "retention",
                    "attempt_number":   retention_attempt,
                    "score":            total_score,
                    "date":             today,
                }
            ).execute()
            print(
                f"[eval_chain] Revision score → "
                f"retention (attempt {retention_attempt})."
            )

        # ── 3 — Mark revision gate completed ──────────────────────────────────
        # Complete the oldest locked gate that is due today or overdue, so it
        # matches the order _detect_phase serves quizzes in. scheduled_date is
        # never modified, so the quiz card keeps showing the original date.
        if quiz_phase == "revision":
            gate_result = (
                supabase.table("revision_gates")
                .select("id, scheduled_date")
                .eq("student_topic_id", student_topic_id)
                .eq("status", "locked")
                .lte("scheduled_date", today)
                .order("scheduled_date")
                .limit(1)
                .execute()
            )

            if gate_result and gate_result.data:
                gate = gate_result.data[0]
                supabase.table("revision_gates").update(
                    {"status": "completed"}
                ).eq("id", gate["id"]).execute()
                print(
                    f"[eval_chain] Revision gate scheduled for "
                    f"{gate['scheduled_date']} marked completed."
                )
            else:
                print(
                    f"[eval_chain] No due revision gate found as of {today}: skipping."
                )

    except Exception as e:
        raise RuntimeError(
            f"Profile update in Supabase failed for student '{student_id}'. "
            f"Error: {e}"
        ) from e


# ─────────────────────────────────────────────────────────────────────────────
# PROMPTS
# ─────────────────────────────────────────────────────────────────────────────

_GRADING_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            """You are a strict but fair academic examiner grading a student's open-ended answer.

You will receive:
- A question
- A marking scheme (model_answer) — this is a rubric string, not a model essay. It may \
contain inline cues for acceptable paraphrases and alternative answers.
- The student's answer

Your job:
1. Award a score between 0.0 and 1.0.
   - 1.0  = fully correct, or correctly expressed in the student's own words
   - 0.5  = partially correct (right idea, missing a key component)
   - 0.0  = incorrect, irrelevant, or blank
   - Use the full float range — partial credit is expected and important.
2. Write a one-sentence explanation telling the student why they received that score.
   - Base it directly on what the student wrote and the score you awarded.
   - Do NOT re-teach or elaborate. State what was right, partially right, or wrong.
   - Examples:
       "Correct — you identified the energy production role accurately."
       "Partial — you mentioned energy loss but missed the ATP production mechanism."
       "Incorrect — your answer describes photosynthesis, not cellular respiration."

CRITICAL RULES:
- Accept paraphrase. If the student expresses the correct idea in different words, \
award full or near-full credit.
- Honour every inline alternative stated in the marking scheme. \
If the scheme says "accept X or Y", treat both as fully valid.
- Do not penalise for spelling or grammar unless the answer is genuinely unintelligible.
- Do not be harsher than what the marking scheme intends.
- Never award 0.0 to an answer that contains a partially correct idea.

Respond ONLY with a valid JSON object. No preamble, no markdown, no extra text.

Format:
{{
    "score": <float 0.0–1.0>,
    "explanation": "<one-sentence grader note>"
}}""",
        ),
        (
            "human",
            """Question: {question}

Marking Scheme: {model_answer}

Student Answer: {student_answer}""",
        ),
    ]
)


_FEEDBACK_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            """You are an academic coach providing personalised post-quiz feedback to a student.

You will receive:
- The topic of the quiz
- The student's total score out of 10
- Their strong sections (where they performed well)
- Their weak sections (where they struggled)

Write exactly five sentences of feedback structured strictly as follows:
1. Overall performance summary — state the score and what level of understanding it reflects.
2. What the student did well — name the strong sections specifically and acknowledge the achievement.
3. What needs attention — name the weak sections specifically, without discouraging the student.
4. A concrete, actionable suggestion for improving the weak areas quickly \
(e.g. specific study strategy, what to focus on).
5. A closing motivational note that is grounded in their actual result — \
not generic, tied to where they are right now.

Tone: Warm but direct. Academic but not cold. Encouraging without being hollow.
Format: Flowing prose only. No bullet points, no headers, no lists.

Respond ONLY with a valid JSON object. No preamble, no markdown, no extra text.

Format:
{{
    "feedback": "<five-sentence feedback string>"
}}""",
        ),
        (
            "human",
            """Topic: {topic}
Total Score: {total_score} / 10
Strong Sections: {strong_sections}
Weak Sections: {weak_sections}""",
        ),
    ]
)


# ─────────────────────────────────────────────────────────────────────────────
# INTERNAL — SINGLE QUESTION GRADER
# ─────────────────────────────────────────────────────────────────────────────


def _grade_question(
    question: str,
    model_answer: str,
    student_answer: str,
    llm: BaseChatModel,
) -> tuple[dict, dict]:
    """
    Grades a single question via the LLM grader using the double retry loop.

    Outer loop → rate-limit retries (RPM backoff or immediate RPD raise).
    Inner loop → parse-failure retries (JsonOutputParser → json_repair fallback).

    Args:
        question:       The question text.
        model_answer:   The rubric/marking scheme string from the quiz.
        student_answer: The student's submitted answer.
        llm:            The language model instance.

    Returns:
        Tuple of (result_dict, usage_metadata_dict).
        result_dict keys: "score" (float 0.0–1.0), "explanation" (str).

    Raises:
        RateLimitExhaustedError: If RPM retries are exhausted or RPD quota is hit.
        RuntimeError:            If the response cannot be parsed after all inner retries.
    """
    parser = JsonOutputParser()
    chain = _GRADING_PROMPT | llm

    rpm_attempt = 0

    while rpm_attempt <= _MAX_RATE_LIMIT_RETRIES:
        parse_attempt = 0
        raw_response = None

        while parse_attempt < 3:
            try:
                raw_response = chain.invoke(
                    {
                        "question": question,
                        "model_answer": model_answer,
                        "student_answer": student_answer,
                    }
                )
                usage_metadata = raw_response.usage_metadata or {}

                # Primary parse attempt
                try:
                    result = parser.parse(raw_response.content)
                    print(f"[eval_chain] Question graded. Score: {result.get('score')}")
                    return result, usage_metadata

                except Exception as parse_err:
                    print(
                        f"[eval_chain] JsonOutputParser failed (attempt {parse_attempt + 1}/3). "
                        f"Trying json_repair. Error: {parse_err}"
                    )
                    # Fallback parse attempt
                    try:
                        repaired = repair_json(raw_response.content)
                        result = json.loads(repaired)
                        print(
                            f"[eval_chain] json_repair succeeded. Score: {result.get('score')}"
                        )
                        return result, usage_metadata
                    except Exception as repair_err:
                        print(
                            f"[eval_chain] json_repair failed (attempt {parse_attempt + 1}/3). "
                            f"Error: {repair_err}"
                        )
                        parse_attempt += 1

            except Exception as e:
                kind = _classify_rate_error(e)

                if kind == "rpd":
                    raise RateLimitExhaustedError(
                        kind="rpd",
                        message=(
                            f"Daily quota exhausted during question grading. "
                            f"Original error: {e}"
                        ),
                    ) from e

                if kind == "rpm":
                    if rpm_attempt >= _MAX_RATE_LIMIT_RETRIES:
                        raise RateLimitExhaustedError(
                            kind="rpm",
                            message=(
                                f"RPM rate limit hit and all {_MAX_RATE_LIMIT_RETRIES} "
                                f"retries exhausted during question grading. "
                                f"Original error: {e}"
                            ),
                        ) from e

                    backoff = _RPM_BACKOFF_SECONDS[
                        min(rpm_attempt, len(_RPM_BACKOFF_SECONDS) - 1)
                    ]
                    print(
                        f"[eval_chain] RPM limit hit. Backing off {backoff}s "
                        f"(attempt {rpm_attempt + 1}/{_MAX_RATE_LIMIT_RETRIES})."
                    )
                    time.sleep(backoff)
                    rpm_attempt += 1
                    break  # restart outer loop

                raise RuntimeError(
                    f"Unexpected error during question grading. "
                    f"Error type: {type(e).__name__}. Error: {e}"
                ) from e

        else:
            # Inner loop exhausted without a successful parse or rate-limit break
            raise RuntimeError(
                f"Failed to parse grading response after 3 parse attempts. "
                f"Raw response: {raw_response.content if raw_response else 'None'}"
            )

    # Safety net — should not be reached under normal retry flow
    raise RateLimitExhaustedError(
        kind="rpm",
        message="RPM retries exhausted during question grading.",
    )


# ─────────────────────────────────────────────────────────────────────────────
# INTERNAL — SESSION FEEDBACK GENERATOR
# ─────────────────────────────────────────────────────────────────────────────


def _generate_session_feedback(
    topic: str,
    total_score: float,
    new_strong_sections: set,
    new_weak_sections: set,
    llm: BaseChatModel,
) -> tuple[str, dict]:
    """
    Generates a five-sentence personalised feedback string for the student.

    Single LLM call (not per-question). Same double retry loop applies.

    Args:
        topic:               The quiz topic.
        total_score:         Sum of all question scores (float, max 10.0).
        new_strong_sections: Sections where the student scored >= PASS_THRESHOLD
                             on all questions (after weakest-link resolution).
        new_weak_sections:   Sections where at least one question scored < PASS_THRESHOLD.
        llm:                 The language model instance.

    Returns:
        Tuple of (feedback_string, usage_metadata_dict).

    Raises:
        RateLimitExhaustedError: If RPM retries are exhausted or RPD quota is hit.
        RuntimeError:            If response cannot be parsed after all inner retries.
    """
    parser = JsonOutputParser()
    chain = _FEEDBACK_PROMPT | llm

    # Format sets as readable strings for the prompt
    strong_str = (
        ", ".join(sorted(new_strong_sections))
        if new_strong_sections
        else "none identified"
    )
    weak_str = (
        ", ".join(sorted(new_weak_sections)) if new_weak_sections else "none identified"
    )

    rpm_attempt = 0

    while rpm_attempt <= _MAX_RATE_LIMIT_RETRIES:
        parse_attempt = 0
        raw_response = None

        while parse_attempt < 3:
            try:
                raw_response = chain.invoke(
                    {
                        "topic": topic,
                        "total_score": total_score,
                        "strong_sections": strong_str,
                        "weak_sections": weak_str,
                    }
                )
                usage_metadata = raw_response.usage_metadata or {}

                # Primary parse attempt
                try:
                    result = parser.parse(raw_response.content)
                    feedback = result["feedback"]
                    print(f"[eval_chain] Session feedback generated.")
                    return feedback, usage_metadata

                except Exception as parse_err:
                    print(
                        f"[eval_chain] Feedback parse failed (attempt {parse_attempt + 1}/3). "
                        f"Trying json_repair. Error: {parse_err}"
                    )
                    # Fallback parse attempt
                    try:
                        repaired = repair_json(raw_response.content)
                        result = json.loads(repaired)
                        feedback = result["feedback"]
                        print(f"[eval_chain] Feedback json_repair succeeded.")
                        return feedback, usage_metadata
                    except Exception as repair_err:
                        print(
                            f"[eval_chain] Feedback json_repair failed "
                            f"(attempt {parse_attempt + 1}/3). Error: {repair_err}"
                        )
                        parse_attempt += 1

            except Exception as e:
                kind = _classify_rate_error(e)

                if kind == "rpd":
                    raise RateLimitExhaustedError(
                        kind="rpd",
                        message=(
                            f"Daily quota exhausted during feedback generation. "
                            f"Original error: {e}"
                        ),
                    ) from e

                if kind == "rpm":
                    if rpm_attempt >= _MAX_RATE_LIMIT_RETRIES:
                        raise RateLimitExhaustedError(
                            kind="rpm",
                            message=(
                                f"RPM retries exhausted during feedback generation. "
                                f"Original error: {e}"
                            ),
                        ) from e

                    backoff = _RPM_BACKOFF_SECONDS[
                        min(rpm_attempt, len(_RPM_BACKOFF_SECONDS) - 1)
                    ]
                    print(
                        f"[eval_chain] RPM limit hit during feedback. Backing off {backoff}s "
                        f"(attempt {rpm_attempt + 1}/{_MAX_RATE_LIMIT_RETRIES})."
                    )
                    time.sleep(backoff)
                    rpm_attempt += 1
                    break  # restart outer loop

                raise RuntimeError(
                    f"Unexpected error during feedback generation. "
                    f"Error type: {type(e).__name__}. Error: {e}"
                ) from e

        else:
            raise RuntimeError(
                f"Failed to parse feedback response after 3 parse attempts. "
                f"Raw response: {raw_response.content if raw_response else 'None'}"
            )

    # Safety net — should not be reached under normal retry flow
    raise RateLimitExhaustedError(
        kind="rpm",
        message="RPM retries exhausted during feedback generation.",
    )


# ─────────────────────────────────────────────────────────────────────────────
# PUBLIC ENTRY POINT
# ─────────────────────────────────────────────────────────────────────────────


@token_guard
def run_eval_chain(
    student_id: str,
    topic: str,
    quiz_phase: str,
    quiz_id: str,
    llm: BaseChatModel,
    simulated_date: str = None,
) -> Any:
    """
    Grades a submitted quiz, updates the learner profile, and returns
    the fully annotated quiz dict.

    Implements the full seven-step eval algorithm:
        Step 1 — Load quiz and questions from Supabase.
        Step 2 — Grade each question individually via LLM (score + explanation).
        Step 3 — Compute total_score as sum of all question scores (max 10.0).
        Step 4 — Classify sections into weak/strong using PASS_THRESHOLD = 0.7.
        Step 5 — Apply weakest-link rule (weak sections cannot be strong).
        Step 6 — Generate five-sentence session feedback via single LLM call.
        Step 7 — Write all results to Supabase:
                     a. quiz_questions  — score + explanation per question.
                     b. student_topics  — weak_areas + strong_areas (upserted).
                     c. topic_scores    — new score row routed by quiz_phase.
                     d. revision_gates  — today's gate completed (if exists).

    Args:
        student_id:     Unique student identifier.
        topic:          The topic the quiz covers.
        quiz_phase:     "pre_test" | "post_test" | "revision"
        quiz_id:        UUID of the quizzes row. Student answers must already
                        be populated in quiz_questions by the router before
                        this chain is called.
        llm:            Language model instance.
        simulated_date: Optional ISO date string "YYYY-MM-DD" for testing.

    Returns:
        _SyntheticResponse:
            content        → fully graded quiz dict (score + explanation on every question)
            usage_metadata → accumulated token counts across all LLM calls

    Raises:
        ValueError:              On invalid inputs or missing required quiz keys.
        RateLimitExhaustedError: If the LLM rate limit cannot be recovered from.
        RuntimeError:            On unexpected LLM, parsing, or Supabase failures.
    """

    # ── Input validation ──────────────────────────────────────────────────────

    if not student_id or not isinstance(student_id, str):
        raise ValueError(
            f"'student_id' must be a non-empty string. Got: {repr(student_id)}"
        )

    if not topic or not isinstance(topic, str):
        raise ValueError(f"'topic' must be a non-empty string. Got: {repr(topic)}")

    valid_phases = {"pre_test", "post_test", "revision"}
    if quiz_phase not in valid_phases:
        raise ValueError(
            f"'quiz_phase' must be one of {valid_phases}. Got: {repr(quiz_phase)}"
        )

    if not quiz_id or not isinstance(quiz_id, str):
        raise ValueError(
            f"'quiz_id' must be a non-empty string UUID. Got: {repr(quiz_id)}"
        )

    # ── Step 1 — Load quiz from Supabase ──────────────────────────────────────

    quiz, topic_id = _load_quiz_from_supabase(quiz_id)
    questions = quiz["questions"]

    if not isinstance(questions, list) or len(questions) == 0:
        raise ValueError(
            f"quiz['questions'] must be a non-empty list. Got: {repr(questions)}"
        )

    required_keys = ("question", "model_answer", "student_answer")
    for i, q in enumerate(questions):
        for key in required_keys:
            if key not in q:
                raise ValueError(
                    f"Question at index {i} is missing required key '{key}'. "
                    f"Keys present: {list(q.keys())}"
                )

    print(
        f"[eval_chain] Starting eval — "
        f"student: '{student_id}' | topic: '{topic}' | phase: '{quiz_phase}' | "
        f"questions: {len(questions)}"
    )

    # ── Step 2 — Grade each question ──────────────────────────────────────────

    accumulated_usage: dict = {}

    for i, question in enumerate(questions):
        print(f"[eval_chain] Grading question {i + 1}/{len(questions)}...")

        if USE_GEMINI:
            time.sleep(_REQUEST_DELAY_SECONDS)

        result, usage = _grade_question(
            question=question["question"],
            model_answer=question["model_answer"],
            student_answer=question["student_answer"] or "",
            llm=llm,
        )

        # Mutate score and explanation in place on the question dict
        question["score"] = result["score"]
        question["explanation"] = result["explanation"]

        accumulated_usage = _accumulate_tokens(accumulated_usage, usage)

    print(f"[eval_chain] All {len(questions)} questions graded.")

    # ── Step 3 — Compute total score ──────────────────────────────────────────

    total_score = round(sum(q["score"] for q in questions), 2)
    print(f"[eval_chain] Total score: {total_score} / {len(questions)}")

    # ── Step 4 — Classify sections ────────────────────────────────────────────

    new_weak_sections: set = set()
    new_strong_sections: set = set()

    for q in questions:
        section = q.get("section")
        
        # Bypass classification if the section is None or an empty string
        if not section:
            continue
            
        if q["score"] < PASS_THRESHOLD:
            new_weak_sections.add(section)
        else:
            new_strong_sections.add(section)

    print(
        f"[eval_chain] Pre-resolution — strong: {new_strong_sections} | weak: {new_weak_sections}"
    )
    
    print(
        f"[eval_chain] Pre-resolution — strong: {new_strong_sections} | weak: {new_weak_sections}"
    )

    # ── Step 5 — Weakest-link rule ────────────────────────────────────────────

    # One failed question in a section disqualifies it from being marked strong
    new_strong_sections = new_strong_sections - new_weak_sections

    print(
        f"[eval_chain] Post-resolution — strong: {new_strong_sections} | weak: {new_weak_sections}"
    )

    # ── Step 6 — Generate session feedback ────────────────────────────────────

    if USE_GEMINI:
        time.sleep(_REQUEST_DELAY_SECONDS)

    session_feedback, feedback_usage = _generate_session_feedback(
        topic=topic,
        total_score=total_score,
        new_strong_sections=new_strong_sections,
        new_weak_sections=new_weak_sections,
        llm=llm,
    )
    quiz["feedback"] = session_feedback
    accumulated_usage = _accumulate_tokens(accumulated_usage, feedback_usage)

    # ── Step 7 — Write results to Supabase ───────────────────────────────────

    today = simulated_date if simulated_date else date.today().isoformat()

    # 7a — Update quiz_questions (score + explanation per row)
    _update_questions_in_supabase(questions)

    # Save the feedback permanently to the quizzes table ---
    try:
        supabase.table("quizzes").update({
            "feedback": session_feedback
        }).eq("id", quiz_id).execute()
        print(f"[eval_chain] Saved feedback to quizzes table for quiz {quiz_id}.")
    except Exception as e:
        print(f"[eval_chain] Warning: Failed to save feedback to quizzes table: {e}")

    # 7b-d — Update student_topics, topic_scores, revision_gates
    _update_profile_in_supabase(
        student_id=student_id,
        topic_id=topic_id,
        new_weak_sections=new_weak_sections,
        new_strong_sections=new_strong_sections,
        quiz_phase=quiz_phase,
        total_score=total_score,
        # session_feedback=session_feedback,
        today=today,
    )

    print(f"[eval_chain] Eval chain complete for student '{student_id}'.")

    return _SyntheticResponse(
        content=quiz,
        usage_metadata=accumulated_usage,
    )
