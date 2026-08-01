"""
Library Router — Courses + Topics
──────────────────────────────────────────────────────────────────────────────
Endpoints
  Courses
    GET    /library/courses                                  list courses
    POST   /library/courses                                  create course
    DELETE /library/courses/{course_id}                      delete course (cascade)

  Topics
    GET    /library/courses/{course_id}/topics               list topics + breadcrumb
    POST   /library/courses/{course_id}/topics               create topic + RAG ingest
    DELETE /library/courses/{course_id}/topics/{topic_id}    delete topic (cascade)
    POST   /library/courses/{course_id}/topics/{topic_id}/generate-notes
                                                             generate condensed notes
──────────────────────────────────────────────────────────────────────────────
Role limits
  tester  →  max 1 course  |  max 2 topics per course
  paid    →  unlimited

PDF upload rules
  - Must be a PDF (content-type + extension check)
  - Must be ≤ 40 pages (page count via pypdf)
──────────────────────────────────────────────────────────────────────────────
"""

import io
import os
import logging
import tempfile
from uuid import UUID
import uuid
from datetime import datetime, timezone
from typing import List

import pypdf
from fastapi import BackgroundTasks
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    UploadFile,
    File,
    Form,
    status,
    Request,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from app.database import supabase
from app.dependencies import get_current_user, get_llm
from app.schemas.common import SuccessResponse
from app.schemas.library import (
    CreateCourseRequest,
    CourseResponse,
    CoursesListResponse,
    TopicResponse,
    TopicsListResponse,
    CreateTopicResponse,
    GenerateNotesResponse,
)
from app.agent.rag.ingestion.embeddings import get_embedding_model
from app.agent.rag.ingestion.vector_store import (
    get_vector_store,
    add_documents_to_supabase,
)
from app.agent.rag.ingestion.data_ingestion import process_and_load_file
from app.agent.rag.retrieval.retriever import get_topic_chunks
from app.agent.rag.chains.notes_chain import run_notes_chain

logger = logging.getLogger(__name__)

templates = Jinja2Templates(directory="templates")
router = APIRouter(prefix="/library", tags=["Library"])


def _run_notes_chain_safe(*, note_id: str, **kwargs) -> None:
    """
    Wrapper passed to background_tasks.add_task instead of run_notes_chain
    directly. A bare BackgroundTask that raises just logs to server console —
    it has no way to reach the client. This wrapper ensures any failure
    (the new 2-section abort, or literally anything else unexpected) gets
    written back to the notes row, so the polling GET can detect it and
    the frontend can show a toast instead of hanging until timeout.
    """
    try:
        run_notes_chain(**kwargs)
    except Exception as exc:
        logger.error(
            f"[notes_chain] Background generation failed for note {note_id}: {exc}"
        )
        try:
            supabase.table("notes").update({"status": "failed"}).eq(
                "id", note_id
            ).execute()
        except Exception as db_exc:
            logger.error(
                f"[notes_chain] Failed to mark note {note_id} as failed: {db_exc}"
            )


# ─── Constants ────────────────────────────────────────────────────────────────

TESTER_MAX_COURSES = 1
TESTER_MAX_TOPICS = 2
PDF_MAX_PAGES = 40
STORAGE_BUCKET = "notes"

# ─── Ownership guards ─────────────────────────────────────────────────────────


def _get_course(course_id: str, user_id: str) -> dict:
    try:
        resp = (
            supabase.table("courses")
            .select("id, name, user_id")
            .eq("id", course_id)
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
    except Exception as e:
        logger.error(f"Database error fetching course {course_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database temporarily unavailable.",
        )

    if not resp.data:
        raise HTTPException(status_code=404, detail="Course not found")
    return resp.data[0]


def _get_topic(topic_id: str, course_id: str, user_id: str) -> dict:
    try:
        resp = (
            supabase.table("topics")
            .select("id, course_id, title, user_id, created_at")
            .eq("id", topic_id)
            .eq("course_id", course_id)
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
    except Exception as e:
        logger.error(f"Database error fetching topic {topic_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database temporarily unavailable.",
        )

    if not resp.data:
        raise HTTPException(status_code=404, detail="Topic not found")
    return resp.data[0]


# ─── Shared helpers ───────────────────────────────────────────────────────────


def _get_notes_types(topic_ids: List[str]) -> dict:
    if not topic_ids:
        return {}
    try:
        resp = (
            supabase.table("notes")
            .select("topic_id, type")
            .in_("topic_id", topic_ids)
            .eq("status", "active")
            .execute()
        )
    except Exception as e:
        logger.error(f"Database error fetching notes types: {e}")
        return {
            tid: {"original": False, "condensed": False} for tid in topic_ids
        }  # Graceful degradation

    result: dict = {tid: {"original": False, "condensed": False} for tid in topic_ids}
    for row in resp.data or []:
        tid = row["topic_id"]
        note_type = row["type"]
        if tid in result and note_type in ("original", "condensed"):
            result[tid][note_type] = True
    return result


def _enrich_topics(topics: list, user_id: str) -> List[TopicResponse]:
    if not topics:
        return []
    topic_ids = [t["id"] for t in topics]
    notes_map = _get_notes_types(topic_ids)
    pretest_map = _get_pretest_completion(topic_ids, user_id)  # NEW

    status_resp = (
        supabase.table("notes")
        .select("topic_id, status")
        .in_("topic_id", topic_ids)
        .eq("type", "condensed")
        .execute()
    )
    status_map = {row["topic_id"]: row["status"] for row in (status_resp.data or [])}

    enriched = []
    for t in topics:
        flags = notes_map.get(t["id"], {})
        enriched.append(
            TopicResponse(
                id=t["id"],
                course_id=t["course_id"],
                title=t["title"],
                created_at=t["created_at"],
                has_original_notes=flags.get("original", False),
                has_condensed_notes=flags.get("condensed", False),
                condensed_notes_status=status_map.get(t["id"]),
                pretest_completed=pretest_map.get(t["id"], False),  # NEW
            )
        )
    return enriched

def _get_pretest_completion(topic_ids: List[str], user_id: str) -> dict:
    """Returns {topic_id: bool} — whether a comprehension pretest (attempt_number 0)
    exists for this user's student_topics row on each topic."""
    if not topic_ids:
        return {}
    try:
        st_resp = (
            supabase.table("student_topics")
            .select("id, topic_id")
            .eq("user_id", user_id)
            .in_("topic_id", topic_ids)
            .execute()
        )
    except Exception as e:
        logger.error(f"Database error fetching student_topics: {e}")
        return {tid: False for tid in topic_ids}

    student_topic_rows = st_resp.data or []
    st_id_to_topic_id = {row["id"]: row["topic_id"] for row in student_topic_rows}
    student_topic_ids = list(st_id_to_topic_id.keys())

    result = {tid: False for tid in topic_ids}
    if not student_topic_ids:
        return result

    try:
        scores_resp = (
            supabase.table("topic_scores")
            .select("student_topic_id")
            .in_("student_topic_id", student_topic_ids)
            .eq("score_type", "comprehension")
            .eq("attempt_number", 0)
            .execute()
        )
    except Exception as e:
        logger.error(f"Database error fetching topic_scores: {e}")
        return result

    for row in scores_resp.data or []:
        tid = st_id_to_topic_id.get(row["student_topic_id"])
        if tid:
            result[tid] = True
    return result


def _validate_pdf(file: UploadFile, contents: bytes) -> None:
    is_pdf = (file.content_type or "").lower() in (
        "application/pdf",
        "application/x-pdf",
    ) or (file.filename or "").lower().endswith(".pdf")

    if not is_pdf:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only PDF files are accepted.",
        )
    try:
        reader = pypdf.PdfReader(io.BytesIO(contents))
        page_count = len(reader.pages)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Could not read the PDF. Make sure the file is not corrupted.",
        )
    if page_count > PDF_MAX_PAGES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"PDF exceeds the {PDF_MAX_PAGES}-page limit "
                f"({page_count} pages detected). Upload a shorter document."
            ),
        )


# ══════════════════════════════════════════════════════════════════════════════
# COURSES
# ══════════════════════════════════════════════════════════════════════════════


@router.get("/courses", response_model=CoursesListResponse)
def list_courses(request: Request, current_user: dict = Depends(get_current_user)):
    user_id = current_user["user_id"]
    try:
        resp = (
            supabase.table("courses")
            .select("id, name, created_at")
            .eq("user_id", user_id)
            .order("created_at", desc=False)
            .execute()
        )
        courses = resp.data or []

        # Get topic counts for all these courses in a single query
        course_ids = [c["id"] for c in courses]
        topic_counts = {}

        if course_ids:
            topics_resp = (
                supabase.table("topics")
                .select("course_id")
                .in_("course_id", course_ids)
                .execute()
            )
            for row in topics_resp.data or []:
                cid = row["course_id"]
                topic_counts[cid] = topic_counts.get(cid, 0) + 1

        # Attach topic_count to each course dict
        for course in courses:
            course["topic_count"] = topic_counts.get(course["id"], 0)

        profile_resp = (
            supabase.table("learner_profiles")
            .select("tokens_remaining")
            .eq("user_id", user_id)
            .execute()
        )

        tokens = 0
        if profile_resp.data:
            tokens = profile_resp.data[0].get("tokens_remaining", 0)
    except Exception as e:
        logger.error(f"Failed to list courses for {user_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to retrieve courses at this time.",
        )

    return templates.TemplateResponse(
        request,
        "library.html",
        {
            "request": request,
            "courses": courses,
            "tokens_remaining": tokens,
            "user_role": current_user["role"],
        },
    )


@router.post(
    "/courses", response_model=CourseResponse, status_code=status.HTTP_201_CREATED
)
def create_course(
    body: CreateCourseRequest, current_user: dict = Depends(get_current_user)
):
    user_id = current_user["user_id"]
    role = current_user["role"]

    if role == "tester":
        try:
            count = (
                supabase.table("courses")
                .select("id", count="exact")
                .eq("user_id", user_id)
                .execute()
            )
            if (count.count or 0) >= TESTER_MAX_COURSES:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Free accounts are limited to {TESTER_MAX_COURSES} course. Upgrade to paid to add more.",
                )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to check course limits: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Unable to verify account limits.",
            )

    # 1. Require the ID from the client for true idempotency, but fallback to generating one
    # to prevent crashes if the frontend forgets to send it.
    course_id = body.id

    try:
        row = (
            supabase.table("courses")
            .insert({"id": course_id, "user_id": user_id, "name": body.name.strip()})
            .execute()
        )

        if not row.data:
            raise ValueError("No data returned on course insert.")

        return CourseResponse(**row.data[0])

    except Exception as e:
        error_msg = str(e).lower()

        # 2. Catch the specific PostgreSQL Unique Constraint Violation (Error Code 23505)
        if "23505" in error_msg or "duplicate key" in error_msg:
            logger.info(
                f"Idempotent retry detected for course {course_id}. Fetching existing record."
            )

            # Fetch the phantom write to return it to the client
            existing_row = (
                supabase.table("courses")
                .select("*")
                .eq("id", course_id)
                .eq("user_id", user_id)
                .execute()
            )

            if existing_row.data:
                # Return 200 OK (FastAPI handles overriding the 201 status code automatically when returning from a route)
                return CourseResponse(**existing_row.data[0])
            else:
                # If a duplicate key exists but the user_id doesn't match, it's a UUID collision or a bad actor.
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="A course with this ID already exists.",
                )

        # 3. For any other database/network errors, log and fail securely without manual rollback
        logger.error(f"Failed to create course: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create course. Please try again.",
        )


@router.delete("/courses/{course_id}", response_model=SuccessResponse)
async def delete_course(
    course_id: UUID, current_user: dict = Depends(get_current_user)
):
    user_id = current_user["user_id"]

    try:
        # 1. FETCH STORAGE PATHS BEFORE DB CASCADE
        # We must find all topics for this course, then find all notes for those topics.
        topics_res = (
            supabase.table("topics")
            .select("id")
            .eq("course_id", str(course_id))
            .eq("user_id", user_id)
            .execute()
        )

        storage_paths_to_delete = []
        if topics_res.data:
            topic_ids = [t["id"] for t in topics_res.data]

            # Fetch all notes associated with these topics
            notes_res = (
                supabase.table("notes")
                .select("storage_path")
                .in_("topic_id", topic_ids)
                .execute()
            )

            if notes_res.data:
                # Extract non-null storage paths
                storage_paths_to_delete = [
                    n["storage_path"] for n in notes_res.data if n.get("storage_path")
                ]

        # 2. ATOMIC DATABASE DELETION
        # Thanks to ON DELETE CASCADE, this single command wipes the course,
        # its topics, notes, document_chunks, quizzes, and chats instantly.
        delete_res = (
            supabase.table("courses")
            .delete()
            .eq("id", str(course_id))
            .eq("user_id", user_id)
            .execute()
        )

        if not delete_res.data:
            raise HTTPException(
                status_code=404, detail="Course not found or already deleted."
            )

    except HTTPException:
        raise
    except Exception as e:
        # Catch network drops or database timeouts
        raise HTTPException(
            status_code=500, detail=f"Failed to delete course: {str(e)}"
        )

    # 3. INSTANT GARBAGE COLLECTION (STORAGE)
    # We do this AFTER the DB delete succeeds. If the DB fails, we don't want to
    # accidentally delete the user's files.
    if storage_paths_to_delete:
        try:
            supabase.storage.from_("notes").remove(storage_paths_to_delete)
            print(
                f"🗑️ Deleted {len(storage_paths_to_delete)} orphaned files for course {course_id}"
            )
        except Exception as storage_err:
            # We don't crash the server here because the DB is already safely clean.
            print(
                f"⚠️ Warning: DB course deleted, but failed to clean up some storage files: {storage_err}"
            )

    return SuccessResponse(
        success=True, message="Course and all associated data deleted successfully."
    )


# ══════════════════════════════════════════════════════════════════════════════
# TOPICS
# ══════════════════════════════════════════════════════════════════════════════


@router.get("/courses/{course_id}/topics", response_model=TopicsListResponse)
def list_topics(course_id: UUID, current_user: dict = Depends(get_current_user)):
    user_id = current_user["user_id"]
    course = _get_course(str(course_id), user_id)

    try:
        resp = (
            supabase.table("topics")
            .select("id, course_id, title, created_at")
            .eq("course_id", str(course_id))
            .eq("user_id", user_id)
            .order("created_at", desc=False)
            .execute()
        )
        topics = resp.data or []
    except Exception as e:
        logger.error(f"Failed to list topics for course {course_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to retrieve topics at this time.",
        )

    return TopicsListResponse(
        course_name=course["name"],
        course_id=course_id,
        topics=_enrich_topics(topics, user_id),
        total=len(topics),
    )


@router.post(
    "/courses/{course_id}/topics",
    response_model=CreateTopicResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_topic(
    course_id: UUID,
    # 1. Require topic_id from the frontend via Form data for Idempotency
    topic_id: str = Form(..., description="Idempotent UUID generated by frontend"),
    title: str = Form(..., min_length=1, max_length=200),
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["user_id"]
    role = current_user["role"]

    # 1. Verify course ownership
    course = _get_course(str(course_id), user_id)

    # 2. Check Tester limits
    if role == "tester":
        try:
            count = (
                supabase.table("topics")
                .select("id", count="exact")
                .eq("course_id", str(course_id))
                .eq("user_id", user_id)
                .execute()
            )
            if (count.count or 0) >= TESTER_MAX_TOPICS:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Free accounts are limited to {TESTER_MAX_TOPICS} topics per course. Upgrade to add more.",
                )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to verify topic limits: {e}")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Service unavailable.",
            )

    # 3. Read and validate PDF
    contents = await file.read()
    _validate_pdf(file, contents)

    # 4. Create topic row (Generate UUID first to prevent phantom writes)
    try:
        topic_row = (
            supabase.table("topics")
            .insert(
                {
                    "id": topic_id,
                    "course_id": str(course_id),
                    "user_id": user_id,
                    "title": title.strip(),
                    "status": "pending",  # <-- PENDING STATE PATTERN
                }
            )
            .execute()
        )

        if not topic_row.data:
            raise ValueError("No data returned on topic insert.")

    except Exception as exc:
        error_msg = str(exc).lower()
        if "23505" in error_msg or "duplicate key" in error_msg:
            logger.info(f"Idempotent retry for topic {topic_id}. Checking status.")
            existing_topic = (
                supabase.table("topics").select("*").eq("id", topic_id).execute()
            )

            if existing_topic.data:
                # If it's already active, the entire process finished previously. Return success!
                if existing_topic.data[0].get("status") == "active":
                    note_res = (
                        supabase.table("notes")
                        .select("id")
                        .eq("topic_id", topic_id)
                        .execute()
                    )
                    return CreateTopicResponse(
                        id=topic_id,
                        course_id=course_id,
                        title=title.strip(),
                        note_id=note_res.data[0]["id"] if note_res.data else None,
                        chunks_added=0,  # Already added in a previous run
                        created_at=existing_topic.data[0]["created_at"],
                        requires_pretest=(role == "tester"),
                    )
                # If pending, we just bypass the exception and continue the pipeline!
            else:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN, detail="Topic ID collision."
                )
        else:
            logger.error(f"Topic creation failed: {exc}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to create topic record.",
            )

        # --- Phantom Write Rollback ---
        # (Manual rollback removed in favor of idempotency and 5-min cron cleanup)
        # ------------------------------

    # 5. Create notes row
    storage_path = f"{user_id}/topics/{topic_id}/original.pdf"
    try:
        note_row = (
            supabase.table("notes")
            .insert(
                {
                    "user_id": user_id,
                    "topic_id": topic_id,
                    "type": "original",
                    "storage_path": storage_path,
                    "learning_pace": None,
                    "status": "pending",  # <-- The Pending State Pattern
                }
            )
            .execute()
            .data[0]
        )
        note_id = note_row["id"]
    except Exception as exc:
        if "23505" in str(exc).lower() or "duplicate key" in str(exc).lower():
            # Idempotent recovery for note
            existing_note = (
                supabase.table("notes").select("id").eq("topic_id", topic_id).execute()
            )
            note_id = existing_note.data[0]["id"]
        else:
            logger.error(f"Notes row creation failed for topic {topic_id}: {exc}")
            # Manual Rollback
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to initialize notes record.",
            )

    # 6. Upload PDF to Storage
    try:
        supabase.storage.from_(STORAGE_BUCKET).upload(
            path=storage_path,
            file=contents,
            # Upsert ensures that if we are resuming, we safely overwrite the old phantom file
            file_options={"content-type": "application/pdf", "upsert": "true"},
        )
    except Exception as exc:
        logger.error(f"Storage upload failed for topic {topic_id}: {exc}")
        # CASCADE will kill the note row
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="PDF upload failed. Please try again.",
        )

    # 7. Parse PDF
    tmp_path = None
    documents = []
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp.write(contents)
            tmp.flush()
            tmp_path = tmp.name

        # --- THE FIX: Offload the blocking function to a background thread ---
        # We pass the function name first, followed by the arguments it needs.
        documents = await run_in_threadpool(process_and_load_file, tmp_path)

    except Exception as exc:
        logger.error(f"Data ingestion failed for topic {topic_id}: {exc}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to process the PDF text.",
        )
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)

    if not documents:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="No extractable text found in the PDF.",
        )

    # 8. Embed and write chunks
    try:
        # PER YOUR REQUEST: If resuming, wipe any existing vector chunks for this note to restart cleanly
        # Replace 'document_chunks' with the actual name of your vector table in Supabase
        supabase.table("document_chunks").delete().eq("note_id", note_id).execute()

        embedder = get_embedding_model()
        store = get_vector_store(user_id, embedder)
        embeddings = embedder.embed_documents([doc.page_content for doc in documents])
        add_documents_to_supabase(
            store=store,
            embeddings=embeddings,
            documents=documents,
            condensed=False,
            course=course["name"],
            topic=title.strip(),
            file_name=file.filename or "original.pdf",
            note_id=note_id,
        )
        supabase.table("notes").update({"status": "active"}).eq("id", note_id).execute()
    except Exception as exc:
        logger.error(f"Vector store ingestion failed for topic {topic_id}: {exc}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to process document embeddings.",
        )
        
    # --- ACTIVATE THE TOPIC ---
    # Only runs after Storage and Vector Store succeed!
    supabase.table("topics").update({"status": "active"}).eq(
        "id", topic_id
    ).eq("user_id", user_id).execute()

    # Get the final created_at timestamp for the response
    final_topic = (
        supabase.table("topics").select("created_at").eq("id", topic_id).execute()
    )

    return CreateTopicResponse(
        id=topic_id,
        course_id=course_id,
        title=title.strip(),
        note_id=note_id,
        chunks_added=len(documents),
        created_at=final_topic.data[0]["created_at"],
        requires_pretest=(role == "tester"),
    )


@router.delete("/courses/{course_id}/topics/{topic_id}", response_model=SuccessResponse)
def delete_topic(
    course_id: UUID, topic_id: UUID, current_user: dict = Depends(get_current_user)
):
    user_id = current_user["user_id"]
    _get_course(str(course_id), user_id)

    # 1. Fetch the topic and associated storage paths
    try:
        topic_resp = (
            supabase.table("topics")
            .select("id")
            .eq("id", str(topic_id))
            .eq("course_id", str(course_id))
            .execute()
        )

        # --- NEW: IDEMPOTENCY FIX ---
        # If the topic is already gone, the goal state is achieved. Return success immediately.
        if not topic_resp.data:
            return SuccessResponse(
                success=True,
                message="Topic and all associated files deleted",
                data=None,
            )

        notes_resp = (
            supabase.table("notes")
            .select("storage_path")
            .eq("topic_id", str(topic_id))
            .execute()
        )
        paths = [
            r["storage_path"] for r in (notes_resp.data or []) if r.get("storage_path")
        ]
    except Exception as e:
        logger.error(f"Database error reading topic for deletion {topic_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service unavailable.",
        )

    # 2. Delete from Storage FIRST (Prevents Orphaned Storage Leaks)
    if paths:
        try:
            supabase.storage.from_(STORAGE_BUCKET).remove(paths)
        except Exception as exc:
            # We log this but continue to the DB deletion so the row isn't held hostage
            logger.warning(f"Storage cleanup partially failed on topic delete: {exc}")

    # 3. Delete from Database SECOND (Cascades to notes and vector chunks)
    try:
        supabase.table("topics").delete().eq("id", str(topic_id)).execute()
    except Exception as e:
        logger.error(f"Failed to delete topic {topic_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete topic.",
        )

    return SuccessResponse(
        success=True, message="Topic and all associated files deleted", data=None
    )


@router.post(
    "/courses/{course_id}/topics/{topic_id}/generate-notes",
    response_model=SuccessResponse,
)
async def generate_topic_notes(
    course_id: UUID,
    topic_id: UUID,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user),
    llm=Depends(get_llm),
):
    user_id = current_user["user_id"]
    course = _get_course(str(course_id), user_id)

    try:
        # 1. Fetch the topic details
        topic_resp = (
            supabase.table("topics")
            .select("title")
            .eq("id", str(topic_id))
            .eq("course_id", str(course_id))
            .eq("user_id", user_id)  # <-- ADD STRICT OWNERSHIP
            .eq("status", "active")  # <-- ADD PENDING STATE GUARD
            .execute()
        )
        if not topic_resp.data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Topic not found or is still processing.",
            )
        topic_title = topic_resp.data[0]["title"]

        # --- NEW: IDEMPOTENCY CHECK ---
        # 2. Check if the condensed notes have already been generated
        existing_notes = (
            supabase.table("notes")
            .select("id")
            .eq("topic_id", str(topic_id))
            .eq("type", "condensed")
            .eq("status", "active")  # <-- ADD THIS LINE
            .execute()
        )

        # If they exist, the goal is already achieved. Return success immediately without calling the LLM.
        if existing_notes.data:
            return SuccessResponse(
                success=True,
                message=f"Personalized notes for {topic_title} are already generated.",
            )
        # ------------------------------

        # 3. Fetch the learner's profile
        profile_resp = (
            supabase.table("learner_profiles")
            .select("learning_pace, weak_topics, strong_topics")
            .eq("user_id", user_id)
            .execute()
        )
        profile = profile_resp.data[0] if profile_resp.data else {}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Database error prepping notes generation: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service unavailable.",
        )

    try:
        # 4. Retrieve context from the Vector Store
        embedder = get_embedding_model()
        store = get_vector_store(user_id, embedder)
        topic_map = get_topic_chunks(
            store=store, topic=topic_title, course=course["name"]
        )
        if not topic_map:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No uploaded material found for this topic.",
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Vector store error retrieving chunks for {topic_title}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to retrieve document text.",
        )

        # Clean up any stale/failed row for this topic before starting fresh.
    # Prevents duplicate condensed-notes rows, which _reingest_pdf's
    # existing_note lookup isn't equipped to disambiguate.
    try:
        stale = (
            supabase.table("notes")
            .select("id, storage_path")
            .eq("topic_id", str(topic_id))
            .eq("type", "condensed")
            .neq("status", "active")
            .execute()
        )
        for row in stale.data or []:
            if row.get("storage_path"):
                try:
                    supabase.storage.from_(STORAGE_BUCKET).remove([row["storage_path"]])
                except Exception:
                    pass  # best-effort; cron sweep will catch anything missed
            supabase.table("notes").delete().eq("id", row["id"]).execute()
    except Exception as exc:
        logger.error(f"Failed to clean stale note rows for topic {topic_id}: {exc}")
        # Non-fatal — proceed anyway; worst case is the pre-existing duplicate-row risk

    # Pre-insert now (previously this only happened inside _reingest_pdf,
    # which never runs if generation aborts early — leaving no row to fail).
    try:
        pending_note = (
            supabase.table("notes")
            .insert(
                {
                    "user_id": user_id,
                    "topic_id": str(topic_id),
                    "type": "condensed",
                    "storage_path": None,
                    "learning_pace": profile.get("learning_pace"),
                    "status": "pending",
                }
            )
            .execute()
        )
        note_id = pending_note.data[0]["id"]
    except Exception as exc:
        logger.error(f"Failed to create pending note row for topic {topic_id}: {exc}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to start notes generation.",
        )

    try:
        # 5. Execute the generation chain in the BACKGROUND
        background_tasks.add_task(
            _run_notes_chain_safe,  # CHANGED from run_notes_chain
            note_id=note_id,  # NEW
            student_id=user_id,
            topic_map=topic_map,
            current_topic=topic_title,
            weak_topics=profile.get("weak_topics", []),
            strong_topics=profile.get("strong_topics", []),
            course=course["name"],
            learning_pace=profile.get("learning_pace"),
            llm=llm,
            embedder=embedder,
            store=store,
        )
    except Exception as exc:
        logger.error(f"Failed to queue notes chain for topic {topic_id}: {exc}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to queue notes generation.",
        )

    # This returns instantly, leaving the task running safely in the background!
    return SuccessResponse(
        success=True,
        message=f"Generation started for {topic_title}. This may take a few minutes.",
    )


@router.post(
    "/courses/{course_id}/topics/{topic_id}/regenerate-notes",
    response_model=SuccessResponse,
)
async def regenerate_topic_notes(
    course_id: UUID,
    topic_id: UUID,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user),
    llm=Depends(get_llm),
):
    user_id = current_user["user_id"]
    course = _get_course(str(course_id), user_id)

    # 1. Fetch current profile and note
    try:
        profile_resp = (
            supabase.table("learner_profiles")
            .select("learning_pace, weak_topics, strong_topics")
            .eq("user_id", user_id)
            .execute()
        )
        profile = profile_resp.data[0] if profile_resp.data else {}
        current_pace = profile.get("learning_pace", "Standard")

        notes_resp = (
            supabase.table("notes")
            .select("id, storage_path, learning_pace")
            .eq("topic_id", str(topic_id))
            .eq("type", "condensed")
            .eq("status", "active")
            .execute()
        )

        if not notes_resp.data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No active condensed notes found.",
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Database error: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service unavailable.",
        )

    old_note = notes_resp.data[0]

    # 2. Idempotency/Efficiency Check
    if current_pace.lower() == (old_note.get("learning_pace") or "").lower():
        return SuccessResponse(
            success=True,
            message="Notes already match your pace.",
            data={"storage_path": old_note.get("storage_path")},
        )

    # 3. Generate New Notes (The "Green" Environment)
    # run_notes_chain will create a NEW row in 'notes' with status='pending'
    try:
        topic_resp = (
            supabase.table("topics")
            .select("title")
            .eq("id", str(topic_id))
            .eq("user_id", user_id)  # <-- ADD STRICT OWNERSHIP
            .eq("status", "active")  # <-- ADD PENDING STATE GUARD
            .execute()
        )

        if not topic_resp.data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Topic not found or is still processing.",
            )

        topic_title = topic_resp.data[0]["title"]
        embedder = get_embedding_model()
        store = get_vector_store(user_id, embedder)
        topic_map = get_topic_chunks(
            store=store, topic=topic_title, course=course["name"]
        )

        try:
            supabase.table("notes").update({"status": "processing"}).eq(
                "topic_id", str(topic_id)
            ).eq("type", "condensed").execute()
        except Exception as exc:
            raise HTTPException(
                status_code=500,
                detail="Failed to lock the current notes for regeneration.",
            )

        # This will create a NEW record in the DB because run_notes_chain inserts a new note
        background_tasks.add_task(
            _run_notes_chain_safe,  # CHANGED
            note_id=old_note[
                "id"
            ],  # NEW — reuse the row already locked to "processing" above
            student_id=user_id,
            topic_map=topic_map,
            current_topic=topic_title,
            weak_topics=profile.get("weak_topics", []),
            strong_topics=profile.get("strong_topics", []),
            course=course["name"],
            learning_pace=profile.get("learning_pace"),
            llm=llm,
            embedder=embedder,
            store=store,
        )
    except Exception as exc:
        logger.error(f"Failed to queue notes chain for topic {topic_id}: {exc}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to queue notes generation.",
        )

    # 4. Atomic Switch
    # Delete the old note and storage. Cascading handles vector chunks.
    try:
        supabase.storage.from_(STORAGE_BUCKET).remove([old_note["storage_path"]])
        supabase.table("notes").delete().eq("id", old_note["id"]).execute()
    except Exception as e:
        logger.error(f"Cleanup of old note failed: {e}")
        # We don't raise here because the new note IS active and working.

    return SuccessResponse(
        success=True,
        message=f"Notes regenerating for a {current_pace} learning pace. This may take a few minutes.",
        data={"message": "Old note archived."},
    )


@router.get(
    "/courses/{course_id}/topics/{topic_id}/study", response_model=SuccessResponse
)
def get_study_workspace_data(
    course_id: UUID, topic_id: UUID, current_user: dict = Depends(get_current_user)
):
    user_id = current_user["user_id"]

    try:
        # 1. Fetch Topic (MUST BE ACTIVE)
        topic_resp = (
            supabase.table("topics")
            .select("id, title")
            .eq("id", str(topic_id))
            .eq("course_id", str(course_id))
            .eq("user_id", user_id)
            .eq("status", "active")  # <-- NEW: Enforce Pending State Pattern
            .execute()
        )
        if not topic_resp.data:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Topic not found or is still processing.",
            )
        topic_title = topic_resp.data[0]["title"]

        # 2. Fetch Notes (MUST BE ACTIVE)
        notes_resp = (
            supabase.table("notes")
            .select("type, storage_path")
            .eq("topic_id", str(topic_id))
            .eq("user_id", user_id)
            .eq("status", "active")  # <-- NEW: Enforce Pending State Pattern
            .execute()
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Database error loading workspace: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service unavailable.",
        )

    notes_data = notes_resp.data or []

    # Excellent use of Python's next() generator for efficient extraction!
    original_path = next(
        (note["storage_path"] for note in notes_data if note["type"] == "original"),
        None,
    )
    condensed_path = next(
        (note["storage_path"] for note in notes_data if note["type"] == "condensed"),
        None,
    )

    if not condensed_path:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot enter the study workspace. Please generate AI notes for this topic first.",
        )

    return SuccessResponse(
        success=True,
        message=f"Workspace data retrieved successfully for '{topic_title}'.",
        data={
            "topic_id": str(topic_id),
            "topic_title": topic_title,
            "original_pdf_url": original_path,
            "condensed_pdf_url": condensed_path,
            "workspace_url": f"/workspace/{topic_id}",
        },
    )
