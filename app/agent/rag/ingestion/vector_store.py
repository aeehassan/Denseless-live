# ══════════════════════════════════════════════════════════════════════════════
# app/agent/rag/ingestion/vector_store.py
#
# Vector store layer — Supabase pgvector implementation.
#
# Multi-user design:
#   Every function is scoped to a student_id.  Student isolation is enforced
#   via WHERE user_id = ? on every query and insert.  No student can ever
#   retrieve another's content.
#
# Active backend: Supabase pgvector (document_chunks table)
#
# ─────────────────────────────────────────────────────────────────────────────
# ⚠ SQL SETUP — ran all three functions in my Supabase SQL editor first.
# Dashboard → SQL Editor → New query → paste → Run
# ─────────────────────────────────────────────────────────────────────────────
#
# 1. SIMILARITY SEARCH  (used by query_supabase)
# ──────────────────────────────────────────────
# CREATE OR REPLACE FUNCTION match_document_chunks(
#   query_embedding   vector(768),
#   match_count       int,
#   filter_user_id    uuid,
#   filter_course     text    DEFAULT NULL,
#   filter_topic      text    DEFAULT NULL,
#   filter_condensed  boolean DEFAULT false,
#   score_threshold   float   DEFAULT 0.0
# )
# RETURNS TABLE (
#   id          uuid,
#   content     text,
#   metadata    jsonb,
#   note_id     uuid,
#   chunk_index int,
#   similarity  float
# )
# LANGUAGE plpgsql AS $$
# BEGIN
#   RETURN QUERY
#   SELECT
#     dc.id,
#     dc.content,
#     dc.metadata,
#     dc.note_id,
#     dc.chunk_index,
#     (1 - (dc.embedding <=> query_embedding))::float AS similarity
#   FROM document_chunks dc
#   WHERE dc.user_id = filter_user_id
#     AND (filter_course IS NULL OR dc.metadata->>'course' = filter_course)
#     AND (filter_topic  IS NULL OR dc.metadata->>'topic'  = filter_topic)
#     AND (dc.metadata->>'condensed')::boolean = filter_condensed
#     AND (1 - (dc.embedding <=> query_embedding)) >= score_threshold
#   ORDER BY dc.embedding <=> query_embedding
#   LIMIT match_count;
# END;
# $$;
#
#
# 2. FULL TOPIC SWEEP  (used by fetch_all_documents)
# ────────────────────────────────────────────────────
# CREATE OR REPLACE FUNCTION fetch_document_chunks(
#   filter_user_id  uuid,
#   filter_course   text,
#   filter_topic    text
# )
# RETURNS TABLE (
#   id          uuid,
#   content     text,
#   metadata    jsonb,
#   note_id     uuid,
#   chunk_index int
# )
# LANGUAGE plpgsql AS $$
# BEGIN
#   RETURN QUERY
#   SELECT
#     dc.id,
#     dc.content,
#     dc.metadata,
#     dc.note_id,
#     dc.chunk_index
#   FROM document_chunks dc
#   WHERE dc.user_id   = filter_user_id
#     AND dc.metadata->>'course' = filter_course
#     AND dc.metadata->>'topic'  = filter_topic
#   ORDER BY dc.chunk_index;
# END;
# $$;
#
#
# 3. SECTION EXPANSION  (used by fetch_section_documents)
# ─────────────────────────────────────────────────────────
# CREATE OR REPLACE FUNCTION fetch_section_chunks(
#   filter_user_id  uuid,
#   filter_section  text
# )
# RETURNS TABLE (
#   id          uuid,
#   content     text,
#   metadata    jsonb,
#   note_id     uuid,
#   chunk_index int
# )
# LANGUAGE plpgsql AS $$
# BEGIN
#   RETURN QUERY
#   SELECT
#     dc.id,
#     dc.content,
#     dc.metadata,
#     dc.note_id,
#     dc.chunk_index
#   FROM document_chunks dc
#   WHERE dc.user_id = filter_user_id
#     AND dc.metadata->>'section' = filter_section
#   ORDER BY dc.chunk_index;
# END;
# $$;
#
# ══════════════════════════════════════════════════════════════════════════════

import uuid
import numpy as np
from numpy.typing import NDArray
from typing import List

from langchain_community.embeddings import HuggingFaceEmbeddings
from langchain_core.documents import Document

from app.database import supabase


# ─────────────────────────────────────────────────────────────────────────────
# SUPABASE STORE HANDLE
# ─────────────────────────────────────────────────────────────────────────────


class SupabaseStore:
    """
    Lightweight handle representing a student-scoped Supabase vector store.

    Carries the student_id (= document_chunks.user_id) and the embedder
    so all store operations have the student context they need without
    passing student_id through every downstream function call.

    In Chroma, isolation was achieved via separate collections.
    Here, isolation is enforced via WHERE user_id = ? on every operation.
    No student can ever retrieve another student's content.

    Attributes:
        student_id: UUID string of the authenticated student.
        embedder:   Initialised HuggingFaceEmbeddings instance.
    """

    def __init__(self, student_id: str, embedder: HuggingFaceEmbeddings) -> None:
        self.student_id = student_id
        self.embedder = embedder

    def __repr__(self) -> str:
        return f"SupabaseStore(student_id='{self.student_id}')"


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 1 — INITIALISATION
# ─────────────────────────────────────────────────────────────────────────────


def get_supabase_store(
    student_id: str,
    embedder: HuggingFaceEmbeddings,
) -> SupabaseStore:
    """
    Initialise a Supabase vector store scoped to a specific student.

    Mirrors get_chroma_store() in interface — returns a store handle that
    all downstream functions (add, query, fetch) operate against.

    No collection is created on disk. The store handle simply encapsulates
    student context. The underlying data lives in the document_chunks table.

    Args:
        student_id: Unique identifier for the student (users.id UUID).
        embedder:   Initialised HuggingFaceEmbeddings instance.

    Returns:
        SupabaseStore scoped exclusively to this student.

    Raises:
        RuntimeError: If the document count query fails.
    """
    print(f"Initialising Supabase store — student: '{student_id}'")

    try:
        result = (
            supabase.table("document_chunks")
            .select("id", count="exact")
            .eq("user_id", student_id)
            .execute()
        )
        count = result.count or 0
        print(f"  → Supabase store ready. Documents in store: {count}")
    except Exception as e:
        raise RuntimeError(
            f"Failed to count existing documents for student '{student_id}': {e}"
        ) from e

    return SupabaseStore(student_id=student_id, embedder=embedder)


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 2 — INGESTION
# ─────────────────────────────────────────────────────────────────────────────


def add_documents_to_supabase(
    store: SupabaseStore,
    embeddings: list[list[float]] | NDArray[np.float64],
    documents: List[Document],
    condensed: bool,
    course: str,
    topic: str,
    file_name: str,
    note_id: str,
) -> None:
    """
    Add a list of chunked Documents and their embeddings to document_chunks.

    Mirrors add_documents_to_chroma() in logic and interface.

    Deduplication:
        Before inserting, fetches all existing chunks for this student /
        course / topic combination and builds a content-hash set.
        Documents whose page_content already exists are silently skipped.
        Documents and embeddings are filtered in sync so the final lists
        are always guaranteed to be the same length.

    Batching:
        Rows are inserted in batches of 50 to avoid PostgREST payload limits.

    Schema note:
        document_chunks.note_id is a non-nullable FK → notes.id.
        The caller (router or _reingest_pdf in notes_chain) must supply
        a valid note_id created before this call.

    Args:
        store:      Student-scoped SupabaseStore (from get_supabase_store).
        embeddings: Numpy array of embeddings, one per document (shape N×384).
        documents:  List of chunked Document objects from data_ingestion.py.
        condensed:  True if these are condensed notes chunks; False for originals.
        course:     Course name — stored in metadata and used for dedup scoping.
        topic:      Topic name — stored in metadata and used for dedup scoping.
        file_name:  Source PDF filename — stored in metadata.
        note_id:    UUID of the notes row this chunk belongs to (FK).

    Returns:
        None

    Raises:
        ValueError:   If documents and embeddings lengths do not match.
        RuntimeError: If fetching existing documents or batch insertion fails.
    """
    if not documents:
        print("  ⚠ No documents provided — skipping Supabase insertion.")
        return

    if len(documents) != len(embeddings):
        raise ValueError(
            f"Number of documents ({len(documents)}) must match "
            f"number of embeddings ({len(embeddings)})."
        )

    student_id = store.student_id

    # ── Step 1: Fetch existing content hashes for deduplication ──────────────
    # Scoped to this student's course+topic so the dedup check is targeted
    # rather than scanning the entire student store.
    try:
        existing_result = supabase.rpc(
            "fetch_document_chunks",
            {
                "filter_user_id": student_id,
                "filter_course": course,
                "filter_topic": topic,
            },
        ).execute()

        existing_hashes: set[int] = {
            hash(row["content"].strip())
            for row in existing_result.data
            if row.get("content")
        }

        print(
            f"  [vector_store] {len(existing_hashes)} existing chunk(s) found "
            f"for course='{course}', topic='{topic}'."
        )

    except Exception as e:
        raise RuntimeError(
            f"Failed to fetch existing documents during deduplication check. "
            f"| Error: {e}"
        ) from e

    # ── Step 2: Filter documents and embeddings in sync ───────────────────────
    new_pairs = [
        (doc, emb)
        for doc, emb in zip(documents, embeddings)
        if hash(doc.page_content.strip()) not in existing_hashes
    ]

    skipped = len(documents) - len(new_pairs)
    if skipped > 0:
        print(f"  [vector_store] {skipped} duplicate chunk(s) skipped.")

    if not new_pairs:
        print(
            "  [vector_store] ✓ All documents already exist in store — nothing to add."
        )
        return

    new_documents, new_embeddings = zip(*new_pairs)

    # ── Step 3: Build insertion rows ──────────────────────────────────────────
    source = f"{course}_{topic}_{file_name}"
    rows = []

    for i, (doc, embedding) in enumerate(zip(new_documents, new_embeddings)):
        metadata = dict(doc.metadata)
        metadata["course"] = course
        metadata["topic"] = topic
        metadata["condensed"] = condensed
        metadata["source"] = source
        metadata["doc_index"] = i
        metadata["content_length"] = len(doc.page_content)

        # Safely handle both standard lists and Numpy arrays for embeddings
        safe_embedding = embedding.tolist() if hasattr(embedding, "tolist") else embedding

        rows.append(
            {
                "id": str(uuid.uuid4()),
                "note_id": note_id,
                "user_id": student_id,
                "content": doc.page_content,
                "embedding": safe_embedding,  
                "chunk_index": i,
                "metadata": metadata,
            }
        )

    # ── Step 4: Batch insert (50 rows per request) ────────────────────────────
    try:
        print(
            f"  [vector_store] Adding {len(rows)} new chunk(s) to Supabase..."
        )
        batch_size = 50
        for batch_start in range(0, len(rows), batch_size):
            batch = rows[batch_start : batch_start + batch_size]
            supabase.table("document_chunks").insert(batch).execute()

        print(f"  [vector_store] ✓ Successfully added {len(rows)} chunk(s).")

    except Exception as e:
        raise RuntimeError(
            f"Failed to insert documents into Supabase. "
            f"Attempted to insert {len(rows)} chunk(s). | Error: {e}"
        ) from e


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 3 — RETRIEVAL
# ─────────────────────────────────────────────────────────────────────────────


def query_supabase(
    store: SupabaseStore,
    query: str,
    top_k: int = 5,
    score_threshold: float = 0.5,
    course: str | None = None,
    topic: str | None = None,
    condensed: bool = False,
) -> List[Document]:
    """
    Run a semantic similarity search against the student's document_chunks.

    Mirrors query_chroma() in interface and behaviour.

    Embeds the query string using the store's embedder, then calls the
    match_document_chunks SQL function which applies cosine similarity
    (via pgvector <=> operator), optional metadata filters, and the
    score threshold entirely in Postgres — only passing chunks are returned.

    Deduplication:
        Identical page_content strings are collapsed to one chunk.
        First occurrence wins. This mirrors the Chroma dedup logic.

    Score threshold:
        Applied inside the SQL function as:
            (1 - (embedding <=> query_embedding)) >= score_threshold
        0.5 → balanced starting point.
        0.1 → too lenient.  0.9 → too strict (may return nothing).

    Args:
        store:           Student-scoped SupabaseStore.
        query:           The question or topic string to search for.
        top_k:           Number of most relevant chunks to return (default 5).
        score_threshold: Minimum cosine similarity for a chunk to pass (0.0–1.0).
        course:          Optional — filter to a specific course.
        topic:           Optional — filter to a specific topic.
        condensed:       If True, searches condensed notes chunks only.

    Returns:
        List of Document objects, most relevant first, each with full metadata.

    Raises:
        RuntimeError: If embedding or RPC call fails.
    """
    print(
        f"Querying Supabase (top_k={top_k}, threshold={score_threshold}): "
        f"'{query[:60]}...'"
    )

    try:
        # Embed the query string (BGE prefix applied by caller in retriever.py)
        query_embedding: list = store.embedder.embed_query(query)

        result = supabase.rpc(
            "match_document_chunks",
            {
                "query_embedding": query_embedding,
                "match_count": top_k,
                "filter_user_id": store.student_id,
                "filter_course": course,
                "filter_topic": topic,
                "filter_condensed": condensed,
                "score_threshold": score_threshold,
            },
        ).execute()

        if not result.data:
            print("  → No results returned from Supabase.")
            return []

        # Deduplicate by page_content — same as Chroma post-processing
        seen_contents: set[str] = set()
        documents: List[Document] = []

        for row in result.data:
            content = row["content"].strip()
            if content in seen_contents:
                continue
            seen_contents.add(content)

            metadata = dict(row.get("metadata") or {})
            metadata["similarity"] = row["similarity"]

            documents.append(
                Document(page_content=row["content"], metadata=metadata)
            )

        print(
            f"  → Retrieved {len(result.data)} chunk(s), "
            f"{len(documents)} unique passed threshold."
        )
        return documents

    except Exception as e:
        print(f"Error querying Supabase vector store: {e}")
        raise


def fetch_all_documents(
    store: SupabaseStore,
    course: str,
    topic: str,
) -> List[Document]:
    """
    Fetch every document chunk for a student's course + topic without ranking.

    Used by get_topic_chunks() in retriever.py to perform a full sweep of the
    student's material before grouping into sections. Returns only original — 
    this mirrors get_topic_chunks()'s existing behaviour where all content is 
    fetched for notes and quiz chains.

    No similarity scoring — results are ordered by chunk_index (ingestion order).

    Args:
        store:  Student-scoped SupabaseStore.
        course: Course name to filter on.
        topic:  Topic name to filter on.

    Returns:
        All Document objects for this student / course / topic, ordered by
        chunk_index. Empty list if none exist.

    Raises:
        RuntimeError: If the RPC call fails.
    """
    try:
        result = supabase.rpc(
            "fetch_document_chunks",
            {
                "filter_user_id": store.student_id,
                "filter_course": course,
                "filter_topic": topic,
                "filter_condensed": False,
            },
        ).execute()

        if not result.data:
            return []

        return [
            Document(
                page_content=row["content"],
                metadata=dict(row.get("metadata") or {}),
            )
            for row in result.data
        ]

    except Exception as e:
        raise RuntimeError(
            f"fetch_all_documents failed for student='{store.student_id}', "
            f"course='{course}', topic='{topic}'. | Error: {e}"
        ) from e


def fetch_section_documents(
    store: SupabaseStore,
    section: str,
) -> List[Document]:
    """
    Fetch all chunks tagged with a given section name for a student.

    Used by _expand_with_section_context() in retriever.py to pull all
    sibling chunks that share the same section heading as the initial
    seed results. This enriches the LLM context with the full section
    rather than just the matched fragment.

    No condensed filter is applied — matches the original _expand_with_section_context
    behaviour where all chunks in a section are fetched regardless of condensed status.

    Args:
        store:   Student-scoped SupabaseStore.
        section: Section name from metadata (metadata->>'section').

    Returns:
        All Document objects tagged with this section, ordered by chunk_index.
        Empty list if none found (non-fatal — caller handles gracefully).

    Raises:
        RuntimeError: If the RPC call fails.
    """
    try:
        result = supabase.rpc(
            "fetch_section_chunks",
            {
                "filter_user_id": store.student_id,
                "filter_section": section,
            },
        ).execute()

        if not result.data:
            return []

        return [
            Document(
                page_content=row["content"],
                metadata=dict(row.get("metadata") or {}),
            )
            for row in result.data
        ]

    except Exception as e:
        raise RuntimeError(
            f"fetch_section_documents failed for student='{store.student_id}', "
            f"section='{section}'. | Error: {e}"
        ) from e


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 4 — FACTORIES
# ─────────────────────────────────────────────────────────────────────────────


def query_store(
    store: SupabaseStore,
    query: str,
    top_k: int = 5,
    score_threshold: float = 0.5,
    course: str | None = None,
    topic: str | None = None,
    condensed: bool = False,
) -> List[Document]:
    """
    Single query entry point used exclusively by retriever.py.

    Retriever.py never calls query_supabase() directly — only this function.
    This preserves the original design where retriever.py is backend-agnostic
    and any backend change is isolated to vector_store.py.

    Args:
        store:           Student-scoped SupabaseStore.
        query:           The question or topic string to search for.
        top_k:           Number of most relevant chunks to return.
        score_threshold: Minimum relevance score for a chunk to pass.
        course:          Optional course filter.
        topic:           Optional topic filter.
        condensed:       If True, search condensed notes only.

    Returns:
        List of relevant Document objects with full metadata.
    """
    return query_supabase(
        store=store,
        query=query,
        top_k=top_k,
        score_threshold=score_threshold,
        course=course,
        topic=topic,
        condensed=condensed,
    )


def get_vector_store(
    student_id: str,
    embedder: HuggingFaceEmbeddings,
) -> SupabaseStore:
    """
    Single store initialisation entry point used by routers and chains.

    Chains and routers never call get_supabase_store() directly — only this
    function. Keeps the backend swap transparent to all callers.

    Args:
        student_id: Unique identifier for the student.
        embedder:   Initialised embedding model instance.

    Returns:
        Initialised, student-scoped SupabaseStore.
    """
    print(f"Vector store backend: 'supabase' | student: '{student_id}'")
    return get_supabase_store(student_id=student_id, embedder=embedder)