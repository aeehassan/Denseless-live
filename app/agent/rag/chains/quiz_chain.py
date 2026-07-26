"""
quiz_chain.py
─────────────────────────────────────────────────────────────────────────────
Generates a 10-question, three-level assessment quiz grounded in retrieved
PDF chunks for a given course and topic.

Assessment structure (fixed, pace-independent):
    Surface-Level    3 questions  — recognition and recall
    Conceptual       4 questions  — relationships and processes
    Deep-Level       3 questions  — application and inference

Each question is returned with a rubric-style model_answer string grounded
in the retrieved material. student_answer, score, and explanation are
scaffolded as null — they are filled by the router (student submission) and
eval_chain (grading) respectively.

After generation, the quiz and its questions are persisted directly to
Supabase (quizzes + quiz_questions tables). No local files are written.
The router reads questions from the DB.

Rate-limit architecture mirrors notes_chain.py and qa_chain.py:
    USE_GEMINI = False  →  local Ollama, no delays, outer retry loop inactive
    USE_GEMINI = True   →  Gemini API, inter-call delays + RPM backoff active
"""

import json
import time
import logging

from typing import Any, List, Dict
from postgrest.exceptions import APIError
from app.agent.rag.prompts import QUIZ_PROMPT

from langchain_core.language_models import BaseChatModel
from langchain_core.documents import Document
from langchain_core.output_parsers import JsonOutputParser
from json_repair import repair_json

from app.database import supabase
from app.services.token_service import token_guard
from app.agent.rag.retrieval.retriever import get_topic_chunks, get_semantic_chunks
from app.agent.rag.ingestion.vector_store import SupabaseStore, fetch_section_documents

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# RATE-LIMIT CONFIGURATION
# ─────────────────────────────────────────────────────────────────────────────

USE_GEMINI: bool = True

_REQUEST_DELAY_SECONDS = 5
_RPM_BACKOFF_SECONDS = [15, 30, 60]
_MAX_RATE_LIMIT_RETRIES = 3
_MAX_QUIZ_RETRIES = 3

# ─────────────────────────────────────────────────────────────────────────────
# ASSESSMENT CONSTANTS
# ─────────────────────────────────────────────────────────────────────────────

_TOTAL_QUESTIONS = 10
_SURFACE_COUNT = 3
_CONCEPTUAL_COUNT = 4
_DEEP_COUNT = 3


# ─────────────────────────────────────────────────────────────────────────────
# CUSTOM EXCEPTIONS
# ─────────────────────────────────────────────────────────────────────────────


class RateLimitExhaustedError(RuntimeError):
    """
    Raised when all rate-limit retry attempts are exhausted.

    Attributes:
        kind (str): "rpm" — per-minute limit hit repeatedly.
                    "rpd" — daily quota exhausted, unrecoverable.

    Example:
        raise RateLimitExhaustedError("rpd", "Daily Gemini quota exhausted.")
    """

    def __init__(self, kind: str, message: str):
        if kind not in ("rpm", "rpd"):
            raise ValueError(f"Invalid kind '{kind}'. Must be 'rpm' or 'rpd'.")
        self.kind = kind
        super().__init__(message)


# ─────────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────────


def _classify_rate_error(e: Exception) -> str:
    """
    Classifies an exception as a rate-limit type or unrelated error.

    Inspects the string representation of the exception for known Gemini
    rate-limit signals. Returns one of three categories:
        "rpm"   — per-minute quota hit, recoverable with backoff
        "rpd"   — daily quota exhausted, unrecoverable
        "other" — unrelated error, should not trigger rate-limit handling

    Args:
        e (Exception): Any exception caught during an LLM call.

    Returns:
        str: "rpm", "rpd", or "other".

    Example:
        >>> _classify_rate_error(Exception("429 RESOURCE_EXHAUSTED daily"))
        "rpd"
        >>> _classify_rate_error(Exception("429 Too Many Requests"))
        "rpm"
        >>> _classify_rate_error(ValueError("Invalid JSON"))
        "other"
    """
    msg = str(e).lower()
    if "daily" in msg or "quota" in msg:
        return "rpd"
    if "429" in msg or "rate" in msg or "resource_exhausted" in msg:
        return "rpm"
    return "other"


def _format_chunks(chunks: List[Document]) -> str:
    """
    Formats retrieved chunks into a numbered context block for prompt injection.

    Handles both broad retrieval (documents grouped by section in a dictionary)
    and adaptive retrieval (a flat list of targeted documents). Each chunk is
    prefixed with a continuous, sequential index regardless of the input structure.
    Page metadata is not injected here — source_pages are extracted separately
    from metadata during the post-processing step.

    Args:
        chunks (List[Document] | Dict[str, List[Document]]):
            The retrieved text chunks.
            - Dict: Broad retrieval mapped as {section_title: [Documents]}.
            - List: Adaptive retrieval containing a flat sequence of Documents.

    Returns:
        str: Formatted string block combining all chunk content, ready for prompt injection.

    Example:
        Input (List):
            [Document(page_content="ATP is...", metadata={"page": 4})]
        Input (Dict):
            {"Cell Energy": [Document(page_content="ATP is...", metadata={"page": 4})]}

        Output (for both):
            "[1] ATP is..."
    """
    if not chunks:
        return ""

    lines = []
    i = 1

    # .items() lets you access both the section title and the list of documents
    # Branch 1: Broad Retrieval (Dictionary)
    if isinstance(chunks, dict):
        for section_title, doc_list in chunks.items():
            for doc in doc_list:
                lines.append(f"[{i}] {doc.page_content.strip()}")
                i += 1

    # Branch 2: Adaptive Retrieval (List)
    elif isinstance(chunks, list):
        for doc in chunks:
            lines.append(f"[{i}] {doc.page_content.strip()}")
            i += 1

    return "\n\n".join(lines)


def _get_weak_area_chunks(
    store: SupabaseStore,
    course: str,
    topic: str,
    weak_areas: list[str],
) -> list:
    """
    Fetches chunks from Supabase filtered by specific weak sections.

    Used when the student has prior quiz history and the adaptive system
    targets only their weak areas rather than the full topic. Each section
    in weak_areas is queried independently and results are combined.

    Args:
        store      (SupabaseStore): Initialised student-scoped Supabase store.
        course     (str):           Course name — used as metadata filter.
        topic      (str):           Topic name — used as metadata filter.
        weak_areas (list[str]):     Section names from the learner profile
                                    e.g. ["Algorithm Analysis", "Sorting Methods"]

    Returns:
        list: Combined list of LangChain Document objects across all sections.
              Empty list if all section queries fail.

    Example:
        chunks = _get_weak_area_chunks(
            store, "Computer Science", "Sorting Algorithms",
            ["Algorithm Analysis", "Complexity Theory"]
        )
        # Returns chunks filtered to only those two sections.
    """
    all_chunks = []

    for section in weak_areas:
        try:
            results = fetch_section_documents(
                store=store,
                course=course,
                topic=topic,
                section=section,
            )
            print(f"[quiz_chain] Section '{section}': {len(results)} chunk(s) fetched.")
            all_chunks.extend(results)

        except Exception as e:
            print(
                f"[quiz_chain] WARNING: Failed to fetch chunks for section "
                f"'{section}': {e}. Skipping."
            )

    return all_chunks


def _extract_source_pages(
    chunks: List[Document] | Dict[str, List[Document]],
) -> list[int]:
    """
    Extracts unique page numbers from chunk metadata.

    LLM-generated source_pages are not trusted. This function overrides
    them with ground-truth metadata values. Handles both Dictionary
    (broad retrieval) and List (adaptive/semantic retrieval) structures.

    Args:
        chunks (List[Document] | Dict[str, List[Document]]): Retrieved chunks.

    Returns:
        list[int]: Deduplicated and sorted page numbers.
    """
    seen = set()
    pages = []

    # Branch 1: Dictionary structure (Broad Retrieval)
    if isinstance(chunks, dict):
        for doc_list in chunks.values():
            for doc in doc_list:
                page = doc.metadata.get("page_number")
                if page is not None and page not in seen:
                    seen.add(page)
                    pages.append(int(page))

    # Branch 2: Flat list structure (Adaptive / Semantic Search)
    elif isinstance(chunks, list):
        for doc in chunks:
            page = doc.metadata.get("page_number")
            if page is not None and page not in seen:
                seen.add(page)
                pages.append(int(page))

    return sorted(pages)


def _validate_and_repair_quiz(raw: Any) -> dict:
    """
    Validates quiz output structure and warns on count or distribution mismatch.

    Does not scaffold null fields or map sources — those happen in
    _map_sources_to_questions after per-question semantic search.

    Args:
        raw (Any): Parsed JSON dict from LLM output.

    Returns:
        dict: Quiz dict with questions list intact.

    Raises:
        ValueError: If the top-level 'questions' key is missing entirely.

    Example:
        Input:  {"questions": [{"level": "surface", "question": "...", ...}]}
        Output: Same dict, unchanged — warnings printed if counts are off.
    """
    if "questions" not in raw:
        raise ValueError(
            "LLM output missing top-level 'questions' key. "
            f"Got keys: {list(raw.keys())}"
        )

    questions = raw["questions"]
    total = len(questions)

    if total != _TOTAL_QUESTIONS:
        print(
            f"[quiz_chain] WARNING: Expected {_TOTAL_QUESTIONS} questions, "
            f"got {total}. Proceeding with {total}."
        )

    counts = {"surface": 0, "conceptual": 0, "deep": 0}
    expected = {
        "surface": _SURFACE_COUNT,
        "conceptual": _CONCEPTUAL_COUNT,
        "deep": _DEEP_COUNT,
    }

    for q in questions:
        level = q.get("level", "").lower()
        if level in counts:
            counts[level] += 1

    for level, exp_count in expected.items():
        if counts[level] != exp_count:
            print(
                f"[quiz_chain] WARNING: Expected {exp_count} '{level}' questions, "
                f"got {counts[level]}."
            )

    return {"questions": questions}


def _map_sources_to_questions(
    questions: list[dict],
    store: SupabaseStore,
    course: str,
    topic: str,
) -> list[dict]:
    """
    Maps precise source attribution to each question via per-question semantic search.

    For each question, concatenates the question text and model_answer into a
    search query and calls get_semantic_chunks() with k=3 to find the exact
    chunks the LLM drew from. Page numbers and section titles are extracted
    from chunk metadata and injected into the question dict.

    Also scaffolds student_answer, score, and explanation as null on every
    question. This is the single place where all question fields are finalised.

    Why question + model_answer as the query:
        The model_answer is grounded in the source vocabulary. Using it
        alongside the question produces a richer, more targeted retrieval
        signal than the question alone — especially for surface-level questions
        where the answer is a direct restatement of a chunk.

    source_pages: sorted, deduplicated list of page numbers across all k chunks.
    section:      title from the metadata of the first (most relevant) returned
                  chunk. Injected only if the field exists — omitted silently
                  if not present rather than injecting null.

    Args:
        questions (list[dict]):    Questions list from _validate_and_repair_quiz.
        store     (SupabaseStore): Initialised student-scoped Supabase store.
        course    (str):           Course name — passed to retriever for filtering.
        topic     (str):           Topic name — passed to retriever for filtering.

    Returns:
        list[dict]: Same questions list with source_pages, section (where
                    available), student_answer, score, explanation injected.

    Example:
        Input question:
            {
                "level":        "surface",
                "question":     "What is the time complexity of Quick Sort?",
                "model_answer": "O(n log n) on average.",
                "source_pages": [],
            }
        Output question:
            {
                "level":          "surface",
                "question":       "What is the time complexity of Quick Sort?",
                "model_answer":   "O(n log n) on average.",
                "source_pages":   [4],
                "section":        "Algorithm Analysis",
                "student_answer": null,
                "score":          null,
                "explanation":    null,
            }
    """
    for i, q in enumerate(questions):
        query = f"{q.get('question', '')} {q.get('model_answer', '')}".strip()

        try:
            chunks = get_semantic_chunks(
                query=query,
                store=store,
                top_k=3,
                score_threshold=0.3,
                course=course,
                topic=topic,
            )
        except Exception as e:
            print(
                f"[quiz_chain] WARNING: Source mapping failed for question {i + 1}: {e}. "
                "Falling back to empty source_pages."
            )
            chunks = []

        # Extract and sort page numbers across all returned chunks
        seen_pages = set()
        pages = []
        for chunk in chunks:
            page = chunk.metadata.get("page_number")
            if page is not None and page not in seen_pages:
                seen_pages.add(page)
                pages.append(int(page))

        q["source_pages"] = sorted(pages)

        # Inject section from the first (most relevant) chunk only if present
        if chunks:
            section = chunks[0].metadata.get("section")
            if section:
                q["section"] = section
            else:
                q["section"] = ""

        # Scaffold submission and grading fields
        q["student_answer"] = None
        q["score"] = None
        q["explanation"] = None

        print(
            f"[quiz_chain] Q{i + 1} mapped — "
            f"pages: {q['source_pages']}, "
            f"section: {q.get('section', 'not found')}"
        )

    return questions


def _save_quiz_to_supabase(
    quiz: dict,
    student_id: str,
    topic: str,
    quiz_id: str,  # 🛡️ GUARDRAIL ENFORCED: Accept the client-generated UUID
) -> str:
    """
    Persists the generated quiz directly to Supabase using the Pending State Pattern
    and Client-Generated UUID idempotency.

    Two-step write with atomic switching:
        1. Insert a row into `quizzes` with status='pending' using the client quiz_id.
        2. Batch-insert all questions into `quiz_questions` FK'd to that quiz_id.
        3. Atomically update `quizzes` status to 'active'.
    """
    try:
        # ── Resolve topic title → topic_id ────────────────────────────────────
        topic_result = (
            supabase.table("topics")
            .select("id")
            .eq("user_id", student_id)
            .eq("title", topic)
            .single()
            .execute()
        )

        if not topic_result.data:
            raise RuntimeError(
                f"Topic '{topic}' not found in topics table for student '{student_id}'. "
                f"Ensure the topic exists before generating a quiz."
            )

        topic_id: str = topic_result.data["id"]

        # ── Insert quizzes row with status = 'pending' ─────────────────────────
        # 🛡️ GUARDRAIL ENFORCED: Pending State Pattern
        try:
            quiz_result = (
                supabase.table("quizzes")
                .insert(
                    {
                        "id": quiz_id,  # 🛡️ Client-Generated UUID
                        "user_id": student_id,
                        "topic_id": topic_id,
                        "phase": quiz.get(
                            "phase", "pre_test"
                        ),  # Adjust key based on your dictionary structure
                        "status": "pending",  # Hidden from standard read queries
                    }
                )
                .execute()
            )
        except APIError as db_err:
            # 🛡️ GUARDRAIL ENFORCED: Distributed Idempotency (Duplicate Key 23505)
            if db_err.code == "23505":
                print(
                    f"[quiz_chain] Idempotent retry caught for quiz_id: {quiz_id}. Skipping insert."
                )
                return quiz_id
            raise db_err

        if not quiz_result.data:
            raise RuntimeError(
                f"Failed to create quizzes row for student '{student_id}', "
                f"topic '{topic}'. Insert returned no data."
            )

        print(f"[quiz_chain] → Pending quizzes row created: {quiz_id}")

        # ── Batch-insert quiz_questions ────────────────────────────────────────
        rows = [
            {
                "quiz_id": quiz_id,
                "level": q["level"],
                "question": q["question"],
                "model_answer": q["model_answer"],
                "student_answer": None,
                "score": None,
                "explanation": None,
                "source_pages": q.get("source_pages", []),
                "section": q.get("section"),
            }
            for q in quiz["questions"]
        ]

        questions_result = supabase.table("quiz_questions").insert(rows).execute()

        if not questions_result.data:
            # If question insertion fails, clean up the pending quiz row
            supabase.table("quizzes").delete().eq("id", quiz_id).execute()
            raise RuntimeError(
                f"Failed to insert quiz_questions for quiz '{quiz_id}'. "
                f"Rolled back pending quiz record."
            )

        print(f"[quiz_chain] → {len(rows)} question(s) inserted for quiz '{quiz_id}'.")

        # ── Atomic Switch: Update status to 'active' ───────────────────────────
        # 🛡️ GUARDRAIL ENFORCED: Blue-Green / Atomic State Transition
        update_result = (
            supabase.table("quizzes")
            .update({"status": "active"})
            .eq("id", quiz_id)
            .execute()
        )

        if not update_result.data:
            raise RuntimeError(f"Failed to activate quiz record for ID '{quiz_id}'.")

        print(f"[quiz_chain] → Quiz {quiz_id} successfully switched to ACTIVE.")
        return quiz_id

    except Exception as e:
        logger.error(f"CRITICAL SAVE FAILURE: {repr(e)}")
        # If any unexpected exception occurs, attempt a safe cleanup of the pending record if it exists
        try:
            supabase.table("quizzes").delete().eq("id", quiz_id).eq(
                "status", "pending"
            ).execute()
        except Exception:
            pass

        raise RuntimeError(
            f"Supabase quiz save failed for student '{student_id}', "
            f"topic '{topic}'. Error: {e}"
        ) from e


class _SyntheticResponse:
    """
    Wraps the quiz result and usage metadata into a token_guard-compatible object.

    Mirrors the structure used in notes_chain and qa_chain so token_guard can
    extract usage_metadata consistently across all chains.

    Attributes:
        content        (dict): Processed quiz dict with all questions.
        usage_metadata (dict): Token usage from the LLM call.
        quiz_id        (str):  UUID of the newly created quizzes row in Supabase.

    Example:
        response = _SyntheticResponse(
            content        = {"questions": [...]},
            usage_metadata = {"input_tokens": 800, "output_tokens": 400},
            quiz_id        = "3f2a1b4c-...",
        )
    """

    def __init__(self, content: dict, usage_metadata: dict, quiz_id: str):
        self.content = content
        self.usage_metadata = usage_metadata
        self.quiz_id = quiz_id


# ─────────────────────────────────────────────────────────────────────────────
# INTERNAL LLM CALL
# ─────────────────────────────────────────────────────────────────────────────


def _call_quiz_llm(
    llm: BaseChatModel,
    prompt: str,
) -> tuple[dict, dict]:
    """
    Invokes the LLM with nested retry logic for parse failures and rate limits.

    Retry architecture (two nested loops):
        Outer loop — rate-limit retries (runs exactly once when USE_GEMINI=False)
        Inner loop — parse-failure retries (JsonOutputParser → json_repair)

    On RPD error: raises RateLimitExhaustedError immediately — unrecoverable.
    On RPM error: breaks inner loop, outer loop applies exponential backoff.
    On parse failure: json_repair attempted as fallback before inner retry.

    Args:
        llm    (BaseChatModel): Initialised LangChain chat model.
        prompt (str):           Fully rendered prompt string.

    Returns:
        tuple[dict, dict]: (parsed_json_dict, usage_metadata_dict)

    Raises:
        RateLimitExhaustedError: Daily quota exhausted (kind="rpd") or all
                                  RPM retry attempts exhausted (kind="rpm").
        RuntimeError:            All parse retries failed with non-rate errors.

    Example:
        parsed, usage = _call_quiz_llm(llm, rendered_prompt)
        # parsed → {"questions": [{...}, ...]}
        # usage  → {"input_tokens": 900, "output_tokens": 450, "total_tokens": 1350}
    """
    parser = JsonOutputParser()
    usage_metadata: dict = {}
    last_error = None

    rate_limit_attempts = _MAX_RATE_LIMIT_RETRIES if USE_GEMINI else 1

    for rate_attempt in range(rate_limit_attempts):
        if USE_GEMINI and rate_attempt > 0:
            backoff = _RPM_BACKOFF_SECONDS[
                min(rate_attempt - 1, len(_RPM_BACKOFF_SECONDS) - 1)
            ]
            print(
                f"[quiz_chain] RPM backoff — waiting {backoff}s "
                f"(attempt {rate_attempt + 1}/{rate_limit_attempts})"
            )
            time.sleep(backoff)

        for parse_attempt in range(_MAX_QUIZ_RETRIES):
            try:
                print(
                    f"[quiz_chain] LLM call — "
                    f"rate attempt {rate_attempt + 1}/{rate_limit_attempts}, "
                    f"parse attempt {parse_attempt + 1}/{_MAX_QUIZ_RETRIES}"
                )

                response = llm.invoke(prompt)
                usage_metadata = getattr(response, "usage_metadata", {}) or {}
                raw_text = response.content

                try:
                    parsed = parser.parse(raw_text)
                    print("[quiz_chain] JsonOutputParser succeeded.")
                    return parsed, usage_metadata

                except Exception as parse_err:
                    print(
                        f"[quiz_chain] JsonOutputParser failed: {parse_err}. "
                        "Attempting json_repair fallback."
                    )
                    repaired = repair_json(raw_text)
                    parsed = json.loads(repaired)
                    print("[quiz_chain] json_repair fallback succeeded.")
                    return parsed, usage_metadata

            except Exception as e:
                rate_kind = _classify_rate_error(e)

                if rate_kind == "rpd":
                    raise RateLimitExhaustedError(
                        "rpd",
                        f"Daily Gemini quota exhausted during quiz generation: {e}",
                    ) from e

                if rate_kind == "rpm":
                    print(
                        f"[quiz_chain] RPM rate limit hit: {e}. "
                        "Breaking to outer loop for backoff."
                    )
                    last_error = e
                    break

                last_error = e
                print(
                    f"[quiz_chain] LLM/parse error "
                    f"(parse attempt {parse_attempt + 1}/{_MAX_QUIZ_RETRIES}): {e}"
                )

        else:
            raise RuntimeError(
                f"All {_MAX_QUIZ_RETRIES} parse attempts failed. "
                f"Last error: {last_error}"
            ) from last_error

    raise RateLimitExhaustedError(
        "rpm",
        f"RPM rate limit unresolved after {rate_limit_attempts} attempts. "
        f"Last error: {last_error}",
    ) from last_error


# ─────────────────────────────────────────────────────────────────────────────
# PUBLIC ENTRY POINT
# ─────────────────────────────────────────────────────────────────────────────


@token_guard
def run_quiz_chain(
    student_id: str,
    course: str,
    topic: str,
    weak_areas: list[str],  # empty list = broad retrieval (pre-test / no history)
    quiz_id: str,
    store: SupabaseStore,
    llm: BaseChatModel,
) -> Any:
    """
    Generates a 10-question, three-level assessment quiz grounded in retrieved
    course material for the given student, course, and topic.

    Assessment structure (fixed, pace-independent):
        3 Surface-Level  — recognition and recall
        4 Conceptual     — relationships and processes
        3 Deep-Level     — application and inference

    Questions are open-ended (no MCQ). Each question includes a rubric-style
    model_answer that serves as the marking scheme for eval_chain.

    student_answer, score, and explanation are scaffolded as null:
        student_answer → filled by the router after student submission
        score          → filled by eval_chain (float 0.0–1.0)
        explanation    → filled by eval_chain

    source_pages on every question are overridden from chunk metadata.
    LLM-generated page numbers are not trusted (hallucination confirmed).

    The generated quiz is saved directly to Supabase (quizzes + quiz_questions).
    No local files are written. The router reads questions from the DB.

    This chain is stateless beyond the Supabase write. Attaching student answers,
    marking the revision date as complete, and returning results to the
    frontend are all the router's responsibility.

    Args:
        student_id (str):           Unique student identifier.
                                    Used by token_guard for quota tracking.
        course     (str):           Course name, e.g. "Computer Science".
                                    Injected into the prompt for context.
        topic      (str):           Topic within the course, e.g. "Sorting Algorithms".
                                    Used as the retrieval query via get_topic_chunks().
        weak_areas (list[str]):     Weak section names from the learner profile.
                                    Empty list → broad retrieval via get_topic_chunks().
                                    Non-empty → filtered retrieval via _get_weak_area_chunks()
                                    targeting only sections the student previously failed.
        quiz_id         (str): Client generated quiz identifier (UUID).
        store      (SupabaseStore): Initialised Supabase vector store scoped to
                                    this student.
        llm        (BaseChatModel): Initialised LangChain chat model. Ollama
                                    locally; Gemini 2.5 in production.

    Returns:
        _SyntheticResponse: Object with three attributes:
            .content        (dict) — processed quiz with 10 questions
            .usage_metadata (dict) — token usage from the LLM call
            .quiz_id        (str)  — UUID of the quiz row in Supabase

    Raises:
        ValueError:              If student_id, course, or topic are empty,
                                 or if no chunks are found for the topic.
        RateLimitExhaustedError: If Gemini quota is exhausted and retries
                                 are unrecoverable.
        RuntimeError:            If retrieval, LLM/parse retries, or Supabase
                                 save fails.
    """

    # ── STEP 0: Input validation ──────────────────────────────────────────────
    if not isinstance(student_id, str) or not student_id.strip():
        raise ValueError(
            f"student_id must be a non-empty string. Got: {repr(student_id)}"
        )
    if not isinstance(course, str) or not course.strip():
        raise ValueError(
            "course must be a non-empty string, e.g. 'Computer Science'. "
            f"Got: {repr(course)}"
        )
    if not isinstance(topic, str) or not topic.strip():
        raise ValueError(
            "topic must be a non-empty string, e.g. 'Sorting Algorithms'. "
            f"Got: {repr(topic)}"
        )

    print(
        f"[quiz_chain] Starting — "
        f"student: '{student_id}', course: '{course}', topic: '{topic}'"
    )

    # ── STEP 1: Retrieve chunks (adaptive) ───────────────────────────────────
    try:
        if not weak_areas:
            print(f"[quiz_chain] Broad retrieval — no weak areas on record.")
            chunks = get_topic_chunks(store, topic, course)
        else:
            print(
                f"[quiz_chain] Adaptive retrieval — "
                f"targeting {len(weak_areas)} weak section(s): {weak_areas}"
            )
            chunks = _get_weak_area_chunks(store, course, topic, weak_areas)

    except Exception as e:
        raise RuntimeError(
            f"Retrieval failed for topic '{topic}' in course '{course}': {e}"
        ) from e

    if not chunks:
        raise ValueError(
            f"No material found for topic '{topic}' in course '{course}'. "
            "Ensure the relevant PDF has been ingested and the topic name "
            "matches the material content."
        )

    print(f"[quiz_chain] Retrieved {len(chunks)} chunk(s) for topic '{topic}'.")

    # ── STEP 2: Build prompt ──────────────────────────────────────────────────
    formatted_chunks = _format_chunks(chunks)
    source_pages = _extract_source_pages(chunks)

    prompt = QUIZ_PROMPT.format(
        course=course.strip(),
        topic=topic.strip(),
        chunks=formatted_chunks,
        total=_TOTAL_QUESTIONS,
        surface=_SURFACE_COUNT,
        conceptual=_CONCEPTUAL_COUNT,
        deep=_DEEP_COUNT,
    )

    print(
        f"[quiz_chain] Prompt built — "
        f"chunks: {len(chunks)}, source pages: {source_pages}"
    )

    # ── STEP 3: LLM call ─────────────────────────────────────────────────────
    try:
        parsed, usage_metadata = _call_quiz_llm(llm, prompt)
    except RateLimitExhaustedError:
        raise
    except RuntimeError:
        raise

    # ── STEP 4: Post-process &amp; source mapping ─────────────────────────────────
    try:
        quiz = _validate_and_repair_quiz(parsed)
    except ValueError as e:
        raise ValueError(
            f"Quiz post-processing failed — unexpected LLM output structure: {e}"
        ) from e

    print("[quiz_chain] Running per-question source mapping...")
    quiz["questions"] = _map_sources_to_questions(
        questions=quiz["questions"],
        store=store,
        course=course,
        topic=topic,
    )

    total_generated = len(quiz["questions"])
    print(
        f"[quiz_chain] Complete — "
        f"questions: {total_generated}/{_TOTAL_QUESTIONS}, "
        f"tokens: {usage_metadata.get('total_tokens', 'N/A')}"
    )

    # ── STEP 5: Save to Supabase ──────────────────────────────────────────────
    quiz_id = _save_quiz_to_supabase(quiz, student_id, topic, quiz_id)

    # ── STEP 6: Return ────────────────────────────────────────────────────────
    return _SyntheticResponse(
        content=quiz,
        usage_metadata=usage_metadata,
        quiz_id=quiz_id,
    )
