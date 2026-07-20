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
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Database temporarily unavailable.")
        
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
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Database temporarily unavailable.")
        
    if not resp.data:
        raise HTTPException(status_code=404, detail="Topic not found")
    return resp.data[0]

# ─── Shared helpers ───────────────────────────────────────────────────────────

def _get_notes_types(topic_ids: List[str]) -> dict:
    if not topic_ids:
        return {}
    try:
        resp = supabase.table("notes").select("topic_id, type").in_("topic_id", topic_ids).execute()
    except Exception as e:
        logger.error(f"Database error fetching notes types: {e}")
        return {tid: {"original": False, "condensed": False} for tid in topic_ids} # Graceful degradation
        
    result: dict = {tid: {"original": False, "condensed": False} for tid in topic_ids}
    for row in resp.data or []:
        tid = row["topic_id"]
        note_type = row["type"]
        if tid in result and note_type in ("original", "condensed"):
            result[tid][note_type] = True
    return result

def _enrich_topics(topics: list) -> List[TopicResponse]:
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
    try:
        resp = supabase.table("courses").select("id, name, created_at").eq("user_id", user_id).order("created_at", desc=False).execute()
        courses = resp.data or []
    except Exception as e:
        logger.error(f"Failed to list courses for {user_id}: {e}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Unable to retrieve courses at this time.")
        
    return CoursesListResponse(courses=[CourseResponse(**c) for c in courses], total=len(courses))

@router.post("/courses", response_model=CourseResponse, status_code=status.HTTP_201_CREATED)
def create_course(body: CreateCourseRequest, current_user: dict = Depends(get_current_user)):
    user_id = current_user["user_id"]
    role = current_user["role"]

    if role == "tester":
        try:
            count = supabase.table("courses").select("id", count="exact").eq("user_id", user_id).execute()
            if (count.count or 0) >= TESTER_MAX_COURSES:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Free accounts are limited to {TESTER_MAX_COURSES} course. Upgrade to paid to add more.",
                )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to check course limits: {e}")
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Unable to verify account limits.")

    # Generate the UUID here so we have a target for the rollback!
    course_id = str(uuid.uuid4())

    try:
        row = supabase.table("courses").insert({
            "id": course_id, 
            "user_id": user_id, 
            "name": body.name.strip()
        }).execute()
        
        if not row.data:
            raise ValueError("No data returned on course insert.")
            
        return CourseResponse(**row.data[0])
        
    except Exception as e:
        logger.error(f"Failed to create course: {e}")
        
        # --- NEW: Phantom Write Rollback ---
        try:
            supabase.table("courses").delete().eq("id", course_id).execute()
        except Exception as cleanup_exc:
            logger.error(f"Phantom write cleanup failed for course {course_id}: {cleanup_exc}")
        # -----------------------------------
        
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, 
            detail="Failed to create course. Please try again."
        )
# ══════════════════════════════════════════════════════════════════════════════
# TOPICS
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/courses/{course_id}/topics", response_model=TopicsListResponse)
def list_topics(course_id: UUID, current_user: dict = Depends(get_current_user)):
    user_id = current_user["user_id"]
    course = _get_course(str(course_id), user_id)

    try:
        resp = supabase.table("topics").select("id, course_id, title, created_at").eq("course_id", str(course_id)).eq("user_id", user_id).order("created_at", desc=False).execute()
        topics = resp.data or []
    except Exception as e:
        logger.error(f"Failed to list topics for course {course_id}: {e}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Unable to retrieve topics at this time.")
        
    return TopicsListResponse(
        course_name=course["name"],
        course_id=course_id,
        topics=_enrich_topics(topics),
        total=len(topics),
    )

@router.post("/courses/{course_id}/topics", response_model=CreateTopicResponse, status_code=status.HTTP_201_CREATED)
async def create_topic(
    course_id: UUID,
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
            count = supabase.table("topics").select("id", count="exact").eq("course_id", str(course_id)).eq("user_id", user_id).execute()
            if (count.count or 0) >= TESTER_MAX_TOPICS:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Free accounts are limited to {TESTER_MAX_TOPICS} topics per course. Upgrade to add more.",
                )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to verify topic limits: {e}")
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service unavailable.")

    # 3. Read and validate PDF
    contents = await file.read()
    _validate_pdf(file, contents)

    # 4. Create topic row (Generate UUID first to prevent phantom writes)
    topic_id = str(uuid.uuid4())
    
    try:
        topic_row = supabase.table("topics").insert({
            "id": topic_id,
            "course_id": str(course_id), 
            "user_id": user_id, 
            "title": title.strip()
        }).execute()
        
        if not topic_row.data:
            raise ValueError("No data returned on topic insert.")
            
    except Exception as exc:
        logger.error(f"Topic creation failed: {exc}")
        
        # --- Phantom Write Rollback ---
        try:
            supabase.table("topics").delete().eq("id", topic_id).execute()
        except Exception as cleanup_exc:
            logger.error(f"Phantom write cleanup failed for topic {topic_id}: {cleanup_exc}")
        # ------------------------------
        
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, 
            detail="Failed to create topic record."
        )

    # 5. Create notes row
    storage_path = f"{user_id}/topics/{topic_id}/original.pdf"
    try:
        note_row = supabase.table("notes").insert({
            "user_id": user_id, "topic_id": topic_id, "type": "original", 
            "storage_path": storage_path, "learning_pace": None
        }).execute().data[0]
        note_id = note_row["id"]
    except Exception as exc:
        logger.error(f"Notes row creation failed for topic {topic_id}: {exc}")
        try:
            supabase.table("topics").delete().eq("id", topic_id).execute() # Manual Rollback
        except Exception as cleanup_exc:
            logger.critical(f"Orphan topic created: {topic_id}. Cleanup failed: {cleanup_exc}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to initialize notes record.")

    # 6. Upload PDF to Storage
    try:
        supabase.storage.from_(STORAGE_BUCKET).upload(
            path=storage_path, file=contents, file_options={"content-type": "application/pdf"}
        )
    except Exception as exc:
        logger.error(f"Storage upload failed for topic {topic_id}: {exc}")
        try:
            supabase.table("topics").delete().eq("id", topic_id).execute() # CASCADE will kill the note row
        except Exception:
            pass
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="PDF upload failed. Please try again.")

    # 7. Parse PDF
    tmp_path = None
    documents = []
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp.write(contents)
            tmp.flush()
            tmp_path = tmp.name
        documents = process_and_load_file(tmp_path)
    except Exception as exc:
        logger.error(f"Data ingestion failed for topic {topic_id}: {exc}")
        try:
            supabase.storage.from_(STORAGE_BUCKET).remove([storage_path])
            supabase.table("topics").delete().eq("id", topic_id).execute()
        except Exception:
            pass
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to process the PDF text.")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)

    if not documents:
        try:
            supabase.storage.from_(STORAGE_BUCKET).remove([storage_path])
            supabase.table("topics").delete().eq("id", topic_id).execute()
        except Exception:
            pass
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="No extractable text found in the PDF.")

    # 8. Embed and write chunks
    try:
        embedder = get_embedding_model()
        store = get_vector_store(user_id, embedder)
        embeddings = embedder.embed_documents([doc.page_content for doc in documents])
        add_documents_to_supabase(
            store=store, embeddings=embeddings, documents=documents, condensed=False,
            course=course["name"], topic=title.strip(), file_name=file.filename or "original.pdf", note_id=note_id,
        )
    except Exception as exc:
        logger.error(f"Vector store ingestion failed for topic {topic_id}: {exc}")
        try:
            supabase.storage.from_(STORAGE_BUCKET).remove([storage_path])
            supabase.table("topics").delete().eq("id", topic_id).execute()
        except Exception:
            pass
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to process document embeddings.")

    return CreateTopicResponse(
        id=topic_row["id"], course_id=course_id, title=title.strip(), note_id=note_id,
        chunks_added=len(documents), created_at=topic_row["created_at"], requires_pretest=(role == "tester")
    )


@router.delete("/courses/{course_id}/topics/{topic_id}", response_model=SuccessResponse)
def delete_topic(course_id: UUID, topic_id: UUID, current_user: dict = Depends(get_current_user)):
    user_id = current_user["user_id"]
    _get_course(str(course_id), user_id)

    try:
        topic_resp = supabase.table("topics").select("id").eq("id", str(topic_id)).eq("course_id", str(course_id)).execute()
        if not topic_resp.data:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Topic not found.")
            
        notes_resp = supabase.table("notes").select("storage_path").eq("topic_id", str(topic_id)).execute()
        paths = [r["storage_path"] for r in (notes_resp.data or []) if r.get("storage_path")]
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Database error reading topic for deletion {topic_id}: {e}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service unavailable.")

    # Hard delete (CASCADE)
    try:
        supabase.table("topics").delete().eq("id", str(topic_id)).execute()
    except Exception as e:
        logger.error(f"Failed to delete topic {topic_id}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to delete topic.")

    # Best-effort storage cleanup
    if paths:
        try:
            supabase.storage.from_(STORAGE_BUCKET).remove(paths)
        except Exception as exc:
            logger.warning(f"Storage cleanup partially failed on topic delete: {exc}")

    return SuccessResponse(success=True, message="Topic and all associated files deleted", data=None)


@router.post("/courses/{course_id}/topics/{topic_id}/generate-notes", response_model=SuccessResponse)
async def generate_topic_notes(course_id: UUID, topic_id: UUID, current_user: dict = Depends(get_current_user), llm=Depends(get_llm)):
    user_id = current_user["user_id"]
    course = _get_course(str(course_id), user_id)

    try:
        topic_resp = supabase.table("topics").select("title").eq("id", str(topic_id)).eq("course_id", str(course_id)).execute()
        if not topic_resp.data:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Topic not found.")
        topic_title = topic_resp.data[0]["title"]

        profile_resp = supabase.table("learner_profiles").select("learning_pace, weak_topics, strong_topics").eq("user_id", user_id).execute()
        profile = profile_resp.data[0] if profile_resp.data else {}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Database error prepping notes generation: {e}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service unavailable.")

    try:
        embedder = get_embedding_model()
        store = get_vector_store(user_id, embedder)
        topic_map = get_topic_chunks(store=store, topic=topic_title, course=course["name"])
        if not topic_map:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No uploaded material found for this topic.")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Vector store error retrieving chunks for {topic_title}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to retrieve document text.")

    try:
        run_notes_chain(
            student_id=user_id, topic_map=topic_map, current_topic=topic_title,
            weak_topics=profile.get("weak_topics", []), strong_topics=profile.get("strong_topics", []),
            course=course["name"], learning_pace=profile.get("learning_pace"), llm=llm, embedder=embedder, store=store,
        )
    except Exception as exc:
        logger.error(f"Notes chain failed for topic {topic_id}: {exc}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to generate condensed notes.")

    return SuccessResponse(success=True, message=f"Personalized notes generated successfully for {topic_title}.")


@router.post("/courses/{course_id}/topics/{topic_id}/regenerate-notes", response_model=SuccessResponse)
async def regenerate_topic_notes(course_id: UUID, topic_id: UUID, current_user: dict = Depends(get_current_user), llm=Depends(get_llm)):
    user_id = current_user["user_id"]
    course = _get_course(str(course_id), user_id)

    try:
        profile_resp = supabase.table("learner_profiles").select("learning_pace, weak_topics, strong_topics").eq("user_id", user_id).execute()
        profile = profile_resp.data[0] if profile_resp.data else {}
        current_pace = profile.get("learning_pace", "Standard")

        notes_resp = supabase.table("notes").select("id, storage_path, learning_pace").eq("topic_id", str(topic_id)).eq("type", "condensed").execute()
        if not notes_resp.data:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No condensed notes found to regenerate. Generate notes first.")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Database error prepping regeneration: {e}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service unavailable.")

    old_note = notes_resp.data[0]
    if current_pace.lower() == (old_note.get("learning_pace") or "").lower():
        return SuccessResponse(
            success=True, message=f"Notes already match your '{current_pace}' pace.", data={"storage_path": old_note.get("storage_path")}
        )

    # 4. Strict Cleanup
    try:
        supabase.storage.from_(STORAGE_BUCKET).remove([old_note["storage_path"]])
    except Exception as exc:
        logger.warning(f"Failed to delete old condensed PDF from storage: {exc}")

    try:
        supabase.table("notes").delete().eq("id", old_note["id"]).execute()
    except Exception as e:
        logger.error(f"Database error deleting old note row: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to prepare regeneration.")

    try:
        topic_resp = supabase.table("topics").select("title").eq("id", str(topic_id)).execute()
        topic_title = topic_resp.data[0]["title"]
        embedder = get_embedding_model()
        store = get_vector_store(user_id, embedder)
        topic_map = get_topic_chunks(store=store, topic=topic_title, course=course["name"])
    except Exception as e:
        logger.error(f"Error fetching dependencies for regeneration: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to fetch vector data.")

    try:
        chain_response = run_notes_chain(
            student_id=user_id, topic_map=topic_map, current_topic=topic_title,
            weak_topics=profile.get("weak_topics", []), strong_topics=profile.get("strong_topics", []),
            course=course["name"], learning_pace=current_pace, llm=llm, embedder=embedder, store=store,
        )
    except Exception as exc:
        logger.error(f"Notes regeneration failed for topic {topic_id}: {exc}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to regenerate notes.")

    return SuccessResponse(success=True, message=f"Notes successfully regenerated for a {current_pace} learning pace.", data=chain_response.get("usage_metadata"))


@router.get("/courses/{course_id}/topics/{topic_id}/study", response_model=SuccessResponse)
def get_study_workspace_data(course_id: UUID, topic_id: UUID, current_user: dict = Depends(get_current_user)):
    user_id = current_user["user_id"]

    try:
        topic_resp = supabase.table("topics").select("id, title").eq("id", str(topic_id)).eq("course_id", str(course_id)).eq("user_id", user_id).execute()
        if not topic_resp.data:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Topic not found.")
        topic_title = topic_resp.data[0]["title"]

        notes_resp = supabase.table("notes").select("type, storage_path").eq("topic_id", str(topic_id)).eq("user_id", user_id).execute()
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Database error loading workspace: {e}")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service unavailable.")

    notes_data = notes_resp.data or []
    original_path = next((note["storage_path"] for note in notes_data if note["type"] == "original"), None)
    condensed_path = next((note["storage_path"] for note in notes_data if note["type"] == "condensed"), None)

    if not condensed_path:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot enter the study workspace. Please generate AI notes for this topic first.")

    return SuccessResponse(
        success=True,
        message=f"Workspace data retrieved successfully for '{topic_title}'.",
        data={
            "topic_id": str(topic_id), "topic_title": topic_title,
            "original_pdf_url": original_path, "condensed_pdf_url": condensed_path,
            "workspace_url": f"/workspace/{topic_id}"
        }
    )