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
from datetime import datetime, timezone
from typing import List

import pypdf
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, status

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

router = APIRouter(prefix="/library", tags=["Library"])


# ─── Constants ────────────────────────────────────────────────────────────────

TESTER_MAX_COURSES = 1
TESTER_MAX_TOPICS = 2
PDF_MAX_PAGES = 40
STORAGE_BUCKET = "notes"


# ─── Ownership guards ─────────────────────────────────────────────────────────


def _get_course(course_id: str, user_id: str) -> dict:
    """Return the course row or raise 404."""
    resp = (
        supabase.table("courses")
        .select("id, name, user_id")
        .eq("id", course_id)
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    if not resp.data:
        raise HTTPException(status_code=404, detail="Course not found")
    return resp.data[0]


def _get_topic(topic_id: str, course_id: str, user_id: str) -> dict:
    """Return the topic row or raise 404."""
    resp = (
        supabase.table("topics")
        .select("id, course_id, title, user_id, created_at")
        .eq("id", topic_id)
        .eq("course_id", course_id)
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    if not resp.data:
        raise HTTPException(status_code=404, detail="Topic not found")
    return resp.data[0]


# ─── Shared helpers ───────────────────────────────────────────────────────────


def _get_notes_types(topic_ids: List[str]) -> dict:
    """
    Single-query batch fetch of note types for a list of topic IDs.
    Returns: { topic_id: {"original": bool, "condensed": bool} }
    """
    if not topic_ids:
        return {}
    resp = (
        supabase.table("notes")
        .select("topic_id, type")
        .in_("topic_id", topic_ids)
        .execute()
    )
    result: dict = {tid: {"original": False, "condensed": False} for tid in topic_ids}
    for row in resp.data or []:
        tid = row["topic_id"]
        note_type = row["type"]
        if tid in result and note_type in ("original", "condensed"):
            result[tid][note_type] = True
    return result


def _enrich_topics(topics: list) -> List[TopicResponse]:
    """
    Attach has_original_notes / has_condensed_notes to each topic.
    Uses a single batch query — no N+1.

    Args:
        topics: list of topics

    Returns:
        [
            TopicResponse(
                id="topic_123",
                course_id="course_abc",
                title="Photosynthesis",
                created_at="2026-05-29T10:00:00Z",
                has_original_notes=True,
                has_condensed_notes=True
            ),
            TopicResponse(
                id="topic_456",
                course_id="course_abc",
                title="Cellular Respiration",
                created_at="2026-05-29T11:00:00Z",
                has_original_notes=True,
                has_condensed_notes=False
            )
        ]
    """
    if not topics:
        return []
    notes_map = _get_notes_types([t["id"] for t in topics])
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
            )
        )
    return enriched


def _validate_pdf(file: UploadFile, contents: bytes) -> None:
    """
    Raise HTTP 400 if:
      - the upload is not a PDF  (content-type + extension checked)
      - it exceeds PDF_MAX_PAGES pages
    """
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
def list_courses(current_user: dict = Depends(get_current_user)):
    user_id = current_user["user_id"]
    resp = (
        supabase.table("courses")
        .select("id, name, created_at")
        .eq("user_id", user_id)
        .order("created_at", desc=False)
        .execute()
    )
    courses = resp.data or []
    return CoursesListResponse(
        courses=[CourseResponse(**c) for c in courses],
        total=len(courses),
    )


@router.post(
    "/courses", response_model=CourseResponse, status_code=status.HTTP_201_CREATED
)
def create_course(
    body: CreateCourseRequest,
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["user_id"]
    role = current_user["role"]

    if role == "tester":
        count = (
            supabase.table("courses")
            .select("id", count="exact")
            .eq("user_id", user_id)
            .execute()
        )
        if (count.count or 0) >= TESTER_MAX_COURSES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Free accounts are limited to {TESTER_MAX_COURSES} course. "
                    "Upgrade to paid to add more."
                ),
            )

    row = (
        supabase.table("courses")
        .insert({"user_id": user_id, "name": body.name.strip()})
        .execute()
    ).data[0]
    return CourseResponse(**row)


@router.delete("/courses/{course_id}", response_model=SuccessResponse)
def delete_course(
    course_id: UUID,
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["user_id"]
    _get_course(str(course_id), user_id)  # ownership guard

    # Collect storage paths BEFORE cascade wipes the notes rows
    topic_ids = [
        t["id"]
        for t in (
            supabase.table("topics")
            .select("id")
            .eq("course_id", str(course_id))
            .eq("user_id", user_id)
            .execute()
        ).data
        or []
    ]
    paths: List[str] = []
    if topic_ids:
        notes_resp = (
            supabase.table("notes")
            .select("storage_path")
            .in_("topic_id", topic_ids)
            .execute()
        )
        paths = [
            r["storage_path"] for r in (notes_resp.data or []) if r.get("storage_path")
        ]

    # Hard delete — DB cascade handles every child table
    supabase.table("courses").delete().eq("id", str(course_id)).eq(
        "user_id", user_id
    ).execute()

    # Best-effort storage cleanup
    if paths:
        try:
            supabase.storage.from_(STORAGE_BUCKET).remove(paths)
        except Exception as exc:
            logger.warning("Storage cleanup partially failed on course delete: %s", exc)

    return SuccessResponse(
        success=True, message="Course and all its topics deleted", data=None
    )


# ══════════════════════════════════════════════════════════════════════════════
# TOPICS
# ══════════════════════════════════════════════════════════════════════════════


@router.get("/courses/{course_id}/topics", response_model=TopicsListResponse)
def list_topics(
    course_id: UUID,
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["user_id"]
    course = _get_course(str(course_id), user_id)

    resp = (
        supabase.table("topics")
        .select("id, course_id, title, created_at")
        .eq("course_id", str(course_id))
        .eq("user_id", user_id)
        .order("created_at", desc=False)
        .execute()
    )
    topics = resp.data or []
    return TopicsListResponse(
        course_name=course["name"],
        course_id=course_id,
        topics=_enrich_topics(topics),
        total=len(topics),
    )


@router.post(
    "/courses/{course_id}/topics",
    response_model=CreateTopicResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_topic(
    course_id: UUID,
    title: str = Form(..., min_length=1, max_length=200),
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["user_id"]
    role = current_user["role"]

    # ── 1. Verify course ownership ────────────────────────────────────────────
    course = _get_course(str(course_id), user_id)

    # ── 2. Tester: max 2 topics per course ───────────────────────────────────
    if role == "tester":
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
                detail=(
                    f"Free accounts are limited to {TESTER_MAX_TOPICS} topics per course. "
                    "Upgrade to add more."
                ),
            )

    # ── 3. Read and validate PDF ──────────────────────────────────────────────
    contents = await file.read()
    _validate_pdf(file, contents)

    # ── 4. Create topic row ───────────────────────────────────────────────────
    topic_row = (
        supabase.table("topics")
        .insert(
            {
                "course_id": str(course_id),
                "user_id": user_id,
                "title": title.strip(),
            }
        )
        .execute()
    ).data[0]
    topic_id = topic_row["id"]

    # ── 5. Create original notes row — note_id is required by the vector store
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
                    "learning_pace": None,  # Explicitly setting to None forces a database NULL
                }
            )
            .execute()
        ).data[0]
        note_id = note_row["id"]
    except Exception as exc:
        logger.error("Notes row creation failed for topic %s: %s", topic_id, exc)
        supabase.table("topics").delete().eq("id", topic_id).execute()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create notes record. Please try again.",
        )

    # ── 6. Upload PDF to Supabase Storage ────────────────────────────────────
    try:
        supabase.storage.from_(STORAGE_BUCKET).upload(
            path=storage_path,
            file=contents,
            file_options={"content-type": "application/pdf"},
        )
    except Exception as exc:
        logger.error("Storage upload failed for topic %s: %s", topic_id, exc)
        supabase.table("notes").delete().eq("id", note_id).execute()
        supabase.table("topics").delete().eq("id", topic_id).execute()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="PDF upload failed. Please try again.",
        )

    # ── 7. Parse PDF into LangChain Documents ────────────────────────────────
    tmp_path = None
    documents = []
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp.write(contents)
            tmp.flush()
            tmp_path = tmp.name

        documents = process_and_load_file(tmp_path)

    except Exception as exc:
        logger.error("Data ingestion failed for topic %s: %s", topic_id, exc)
        # Rollback storage and DB
        try:
            supabase.storage.from_(STORAGE_BUCKET).remove([storage_path])
        except Exception:
            pass
        supabase.table("notes").delete().eq("id", note_id).execute()
        supabase.table("topics").delete().eq("id", topic_id).execute()

        # Console message confirming deletion
        logger.info(
            f"Cleanup triggered: Topic {topic_id} and its files were deleted due to PDF parsing failure."
        )

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to process the PDF. Make sure the file is text-based and not corrupted.",
        )
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)

    if not documents:
        supabase.storage.from_(STORAGE_BUCKET).remove([storage_path])
        supabase.table("notes").delete().eq("id", note_id).execute()
        supabase.table("topics").delete().eq("id", topic_id).execute()
        logger.info(
            f"Cleanup triggered: Topic {topic_id} and its files were deleted because the PDF contained no text."
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="No extractable text found in the PDF. Upload a text-based PDF (not a scanned image).",
        )

    # ── 8. Embed and write chunks to the vector store ─────────────────────────
    try:
        embedder = get_embedding_model()
        store = get_vector_store(user_id, embedder)
        embeddings = embedder.embed_documents([doc.page_content for doc in documents])
        add_documents_to_supabase(
            store=store,
            embeddings=embeddings,  # Notice the .tolist() is completely gone!
            documents=documents,
            condensed=False,
            course=course["name"],
            topic=title.strip(),
            file_name=file.filename or "original.pdf",
            note_id=note_id,
        )
    except Exception as exc:
        logger.error("Vector store ingestion failed for topic %s: %s", topic_id, exc)

        # Strict Rollback: Delete the storage file and the DB rows
        try:
            supabase.storage.from_(STORAGE_BUCKET).remove([storage_path])
        except Exception:
            pass
        supabase.table("notes").delete().eq("id", note_id).execute()
        supabase.table("topics").delete().eq("id", topic_id).execute()

        # Console message confirming deletion
        logger.info(
            f"Cleanup triggered: Topic {topic_id} and its files were deleted due to vector chunking failure."
        )

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                "Failed to process document embeddings. "
                "The topic creation was cancelled. Please try again."
            ),
        )


    requires_pretest = (role == "tester")
    return CreateTopicResponse(
        id=topic_row["id"],
        course_id=course_id,
        title=title.strip(),
        note_id=note_id,
        chunks_added=len(documents),
        created_at=topic_row["created_at"],
        requires_pretest=requires_pretest,
    )

    # 
    # // Example frontend fetch call handling the topic creation
    # to redirect to quizzes pretest
    # async function uploadAndCreateTopic(file, courseId) {
    #     // ... [your fetch request logic] ...
        
    #     const data = await response.json();

    #     if (response.ok) {
    #         // Check the flag we just added!
    #         if (data.requires_pretest) {
    #             // It's a tester! Route them to the Quiz UI to take the Pre-Test
    #             window.location.href = `/quizzes/${data.id}?phase=pre_test`; 
    #         } else {
    #             // It's a normal paid user. Route them to the standard AI Workspace
    #             window.location.href = `/workspace/${data.id}`;
    #         }
    #     }
    # }
    # #


@router.delete(
    "/courses/{course_id}/topics/{topic_id}",
    response_model=SuccessResponse,
)
def delete_topic(
    course_id: UUID,
    topic_id: UUID,
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["user_id"]
    _get_course(str(course_id), user_id)  # Ownership guard for the course

    # 1. Verify the topic exists and belongs to this course
    topic_resp = (
        supabase.table("topics")
        .select("id")
        .eq("id", str(topic_id))
        .eq("course_id", str(course_id))
        .execute()
    )
    if not topic_resp.data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Topic not found."
        )

    # 2. Collect storage paths BEFORE cascade wipes the notes rows
    notes_resp = (
        supabase.table("notes")
        .select("storage_path")
        .eq("topic_id", str(topic_id))
        .execute()
    )
    paths = [
        r["storage_path"] for r in (notes_resp.data or []) if r.get("storage_path")
    ]

    # 3. Hard delete — DB cascade handles document_chunks and notes tables
    supabase.table("topics").delete().eq("id", str(topic_id)).execute()

    # 4. Best-effort storage cleanup
    if paths:
        try:
            supabase.storage.from_(STORAGE_BUCKET).remove(paths)
        except Exception as exc:
            logger.warning("Storage cleanup partially failed on topic delete: %s", exc)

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
    current_user: dict = Depends(get_current_user),
    llm=Depends(get_llm),
):
    user_id = current_user["user_id"]
    course = _get_course(str(course_id), user_id)  # Ownership guard

    # 1. Fetch topic details
    topic_resp = (
        supabase.table("topics")
        .select("title")
        .eq("id", str(topic_id))
        .eq("course_id", str(course_id))
        .execute()
    )
    if not topic_resp.data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Topic not found."
        )
    topic_title = topic_resp.data[0]["title"]

    # 2. Fetch Learner Profile for personalization
    profile_resp = (
        supabase.table("learner_profiles")
        .select("learning_pace, weak_topics, strong_topics")
        .eq("user_id", user_id)
        .execute()
    )
    profile = profile_resp.data[0] if profile_resp.data else {}
    learning_pace = profile.get("learning_pace")
    weak_topics = profile.get("weak_topics") or []
    strong_topics = profile.get("strong_topics") or []

    # 3. Setup vector store and fetch all chunks grouped by section
    embedder = get_embedding_model()
    store = get_vector_store(user_id, embedder)

    topic_map = get_topic_chunks(store=store, topic=topic_title, course=course["name"])
    if not topic_map:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No uploaded material found for this topic. Please upload a PDF first.",
        )

    # 4. Run the AI Notes Chain
    try:
        run_notes_chain(
            student_id=user_id,
            topic_map=topic_map,
            current_topic=topic_title,
            weak_topics=weak_topics,
            strong_topics=strong_topics,
            course=course["name"],
            learning_pace=learning_pace,
            llm=llm,
            embedder=embedder,
            store=store,
        )
    except Exception as exc:
        logger.error("Notes chain failed for topic %s: %s", topic_id, exc)
        
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to generate condensed notes. Please try again later.",
        )

    return SuccessResponse(
        success=True,
        message=f"Personalized notes generated successfully for {topic_title}.",
    )


@router.post(
    "/courses/{course_id}/topics/{topic_id}/regenerate-notes",
    response_model=SuccessResponse,
)
async def regenerate_topic_notes(
    course_id: UUID,
    topic_id: UUID,
    current_user: dict = Depends(get_current_user),
    llm=Depends(get_llm),
):
    user_id = current_user["user_id"]
    course = _get_course(str(course_id), user_id)  # Ownership guard

    # 1. Fetch current profile pace
    profile_resp = (
        supabase.table("learner_profiles")
        .select("learning_pace, weak_topics, strong_topics")
        .eq("user_id", user_id)
        .execute()
    )
    profile = profile_resp.data[0] if profile_resp.data else {}
    current_pace = profile.get("learning_pace", "Standard")

    # 2. Fetch existing condensed note and its pace
    notes_resp = (
        supabase.table("notes")
        .select("id, storage_path, learning_pace")
        .eq("topic_id", str(topic_id))
        .eq("type", "condensed")
        .execute()
    )

    if not notes_resp.data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No condensed notes found to regenerate. Generate notes first.",
        )

    old_note = notes_resp.data[0]
    old_pace = old_note.get("learning_pace")

    # 3. Check if paces match (No generation needed)
    if current_pace.lower() == old_pace.lower():
        return SuccessResponse(
            success=True,
            message=f"Notes already match your '{current_pace}' pace. No tokens consumed.",
            data={"storage_path": old_note.get("storage_path")},
        )

    logger.info(
        f"Pace changed from {old_pace} to {current_pace}. Regenerating topic {topic_id}"
    )

    # 4. Strict Cleanup: Delete old storage file and database row
    # The DB cascade will automatically wipe the old condensed vector chunks!
    try:
        supabase.storage.from_(STORAGE_BUCKET).remove([old_note["storage_path"]])
    except Exception as exc:
        logger.warning(f"Failed to delete old condensed PDF from storage: {exc}")

    supabase.table("notes").delete().eq("id", old_note["id"]).execute()

    # 5. Fetch Topic details & Original Vector Chunks
    topic_resp = (
        supabase.table("topics").select("title").eq("id", str(topic_id)).execute()
    )
    topic_title = topic_resp.data[0]["title"]

    embedder = get_embedding_model()
    store = get_vector_store(user_id, embedder)

    # Thanks to our earlier RPC filter, this ONLY pulls the original PDF chunks
    topic_map = get_topic_chunks(store=store, topic=topic_title, course=course["name"])

    # 6. Run AI Notes Chain (Creates new DB row, chunks, and storage file)
    try:
        chain_response = run_notes_chain(
            student_id=user_id,
            topic_map=topic_map,
            current_topic=topic_title,
            weak_topics=profile.get("weak_topics", []),
            strong_topics=profile.get("strong_topics", []),
            course=course["name"],
            learning_pace=current_pace,
            llm=llm,
            embedder=embedder,
            store=store,
        )
    except Exception as exc:
        logger.error("Notes regeneration failed for topic %s: %s", topic_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to regenerate notes. Please try again later.",
        )

    return SuccessResponse(
        success=True,
        message=f"Notes successfully regenerated for a {current_pace} learning pace.",
        data=chain_response.get("usage_metadata"),
    )


@router.get(
    "/courses/{course_id}/topics/{topic_id}/study",
    response_model=SuccessResponse,
)
def get_study_workspace_data(
    course_id: UUID,
    topic_id: UUID,
    current_user: dict = Depends(get_current_user),
):
    # 1. Extract user_id from the authenticated session
    user_id = current_user["user_id"]

    # 2. Verify ownership of the course and topic
    topic_resp = (
        supabase.table("topics")
        .select("id, title")
        .eq("id", str(topic_id))
        .eq("course_id", str(course_id))
        .eq("user_id", user_id)
        .execute()
    )
    
    if not topic_resp.data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, 
            detail="Topic not found."
        )
        
    topic_title = topic_resp.data[0]["title"]

    # 3. Fetch both the original and condensed notes for this topic
    # Using your notes schema which tracks type as either 'original' or 'condensed'
    notes_resp = (
        supabase.table("notes")
        .select("type, storage_path")
        .eq("topic_id", str(topic_id))
        .eq("user_id", user_id)
        .execute()
    )

    notes_data = notes_resp.data or []
    
    # 4. Extract paths
    original_path = next((note["storage_path"] for note in notes_data if note["type"] == "original"), None)
    condensed_path = next((note["storage_path"] for note in notes_data if note["type"] == "condensed"), None)

    # 5. The core rule: Block entry if AI notes haven't been generated
    if not condensed_path:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot enter the study workspace. Please generate AI notes for this topic first."
        )

    # 6. Return the data to the frontend so it can initialize the AI Workspace UI
    return SuccessResponse(
        success=True,
        message=f"Workspace data retrieved successfully for '{topic_title}'.",
        data={
            "topic_id": str(topic_id),
            "topic_title": topic_title,
            "original_pdf_url": original_path,
            "condensed_pdf_url": condensed_path,
            "workspace_url": f"/workspace/{topic_id}" # Optional: URL for your frontend router to consume
        }
    )