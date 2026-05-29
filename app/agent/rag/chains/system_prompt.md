# Denseless — Session Handoff Summary (Complete)

## Project Overview
AI-powered study assistant.
Stack: FastAPI + LangChain + LangGraph, Gemini 2.5 (prod) / Ollama (dev),
Supabase (DB + Storage + pgvector), HTML5 + CSS3 + Jinja2 + Vanilla JS frontend.

---

## Project Structure

DenseLess/
├── app/
│   ├── main.py                          ✅ Done
│   ├── database.py                      ✅ Done
│   ├── dependencies.py                  ✅ Done
│   ├── core/
│   │   └── security.py                  ✅ Done
│   ├── routers/
│   │   └── auth.py                      ✅ Done
│   ├── schemas/
│   │   ├── common.py                    ✅ Done
│   │   └── auth.py                      ✅ Done
│   ├── services/
│   │   ├── quiz_router.py               (unchanged — local, pending router integration)
│   │   └── token_service.py             (unchanged)
│   └── agent/
│       └── rag/
│           ├── ingestion/
│           │   ├── data_ingestion.py    (unchanged — backend-agnostic)
│           │   ├── embeddings.py        (unchanged — backend-agnostic)
│           │   └── vector_store.py      ✅ Done — full Supabase rewrite
│           ├── retrieval/
│           │   └── retriever.py         ✅ Done — Chroma removed
│           ├── chains/
│           │   ├── qa_chain.py          ✅ Done — STM/LTM ported to Supabase
│           │   ├── notes_chain.py       ✅ Done — _reingest_pdf ported to Supabase
│           │   ├── quiz_chain.py        (unchanged — no local storage functions affected)
│           │   └── eval_chain.py        (unchanged — no local storage functions affected)
│           └── prompts.py               (unchanged)
├── templates/
│   └── base.html
├── static/
├── .env                                 ← copy from .env.example
├── .env.example                         ✅ Done
└── requirements.txt

---

## What Was Built This Session

### 1. Foundation Layer
**app/database.py**
  - `supabase: Client` — singleton Supabase client using service_role key.
    Imported by routers, chains, and vector_store.

**app/core/security.py**
  - `hash_password(plain) -> str`
  - `verify_password(plain, hashed) -> bool`
  - `create_access_token(data, expires_delta) -> str`
  - `decode_access_token(token) -> dict`

**app/dependencies.py**
  - `get_current_user(credentials) -> dict`
    Returns: {"user_id": str, "username": str, "role": str}
    Usage: `Depends(get_current_user)` on any protected route.
  - `require_paid(current_user) -> dict`
    Usage: `Depends(require_paid)` to gate paid-only routes.

**app/schemas/common.py**
  - `SuccessResponse` — universal 2xx envelope: {success, message, data}

**app/schemas/auth.py**
  - `SignupRequest` — name, username, password, phone_number, learning_pace
  - `LoginRequest` — username, password
  - `UpdateProfileRequest` — name?, phone_number?, learning_pace? (all optional)
  - `TokenResponse` — access_token, token_type, user_id, username, role
  - `UserResponse` — id, name, username, role, phone_number, created_at
  - `LearnerProfileResponse` — id, user_id, learning_pace, tokens_remaining,
                                tokens_used, strong_topics[], weak_topics[], updated_at

### 2. Auth Router — app/routers/auth.py
Prefix: /auth | Tag: Authentication

  POST   /auth/signup
    Body: SignupRequest
    → Checks username uniqueness (all rows, including soft-deleted — UNIQUE constraint)
    → bcrypt hashes password
    → Inserts users row
    → Inserts learner_profiles row (rollback user on failure)
    Returns: SuccessResponse 201

  POST   /auth/login
    Body: LoginRequest
    → Filters deleted_at IS NULL (only active accounts)
    → Verifies bcrypt hash
    → Issues JWT (sub=user_id, username, role)
    Returns: TokenResponse

  GET    /auth/me
    → Requires Bearer token
    → Returns user + profile in one response (avoids extra round trip)
    Returns: {user: UserResponse, profile: LearnerProfileResponse}

  PATCH  /auth/me
    Body: UpdateProfileRequest
    → Splits fields: name/phone → users table; learning_pace → learner_profiles
    → Only updates supplied fields (partial update)
    Returns: SuccessResponse

  DELETE /auth/account
    → Soft-delete: stamps deleted_at on users row
    → DB trigger fires → copies row to users_archive
    → All child data preserved
    Returns: SuccessResponse

### 3. RAG Pipeline — Supabase Rewrite

**app/agent/rag/ingestion/vector_store.py**

  SupabaseStore class:
    .student_id — maps to document_chunks.user_id
    .embedder   — HuggingFaceEmbeddings instance

  get_supabase_store(student_id, embedder) -> SupabaseStore
  get_vector_store(student_id, embedder) -> SupabaseStore   ← factory, use this

  add_documents_to_supabase(store, embeddings, documents, condensed,
                             course, topic, file_name, note_id) -> None
    ⚠ note_id is required (FK → notes.id). Router creates the notes row first.
    → Deduplicates by content hash (scoped to course+topic)
    → Inserts in batches of 50

  query_supabase(store, query, top_k, score_threshold, course, topic,
                 condensed) -> List[Document]
    → Calls match_document_chunks RPC
    → Deduplicates by page_content

  fetch_all_documents(store, course, topic) -> List[Document]
    → Calls fetch_document_chunks RPC (no score, ordered by chunk_index)
    → Used by get_topic_chunks() in retriever

  fetch_section_documents(store, section) -> List[Document]
    → Calls fetch_section_chunks RPC
    → Used by _expand_with_section_context() in retriever

  query_store(store, query, top_k, score_threshold, course, topic,
              condensed) -> List[Document]   ← factory, retriever uses this

  ⚠ 3 SQL functions must be created in Supabase SQL Editor:
    match_document_chunks  — vector similarity search
    fetch_document_chunks  — full topic sweep (no scoring)
    fetch_section_chunks   — section expansion (no scoring)
  All SQL is in the comment block at the top of vector_store.py.

**app/agent/rag/retrieval/retriever.py**

  get_semantic_chunks(query, store, top_k, score_threshold, course, topic,
                      condensed) -> List[Document]
    → Phase 1: query_store() for seed chunks (BGE prefix applied here)
    → Phase 2: _expand_with_section_context() for sibling chunks
    Used by: qa_chain, eval_chain

  get_topic_chunks(store, topic, course) -> Dict[str, List[Document]]
    → fetch_all_documents() full sweep
    → Groups by section heading, merges duplicate section names
    → Orders sections by first page appearance
    Used by: notes_chain, quiz_chain

### 4. Chain Updates
**quiz_router.py**
Parent orchestrator for the adaptive quiz pipeline.

Handles phase detection, notes_reviewed gating, spaced repetition schedule
generation, and adaptive retrieval routing before delegating to run_quiz_chain.

The `handle_quiz_request` function operates as the parent orchestrator for the adaptive quiz pipeline. An orchestrator is a central routing function that manages workflow validation, state detection, and data preparation before delegating execution to specific tools. For example, the wider system never calls `run_quiz_chain` directly; instead, it routes the student's request through this orchestrator. `handle_quiz_request` acts as a strict gatekeeper to verify database records, determine the current learning phase (such as pre-test or revision), enforce daily quiz limits, and check if prerequisite study notes have been reviewed. Only when all logical conditions are safely satisfied does it supply the resolved database metadata and the correct retrieval strategies to the quiz chain for actual question generation.

To maintain a predictable system flow, this orchestrator is designed to never raise raw exceptions back to the caller. It outputs a standardized dictionary that always includes a **"status"** key indicating the definitive result of the workflow. For example, a successful generation returns an `"ok"` status alongside the generated quiz content and its newly saved Supabase `quiz_id`, while intercepted requests return actionable statuses like `"blocked"`, `"no_quiz_due"`, or `"error"` along with clear, human-readable messages. This predictable shape allows the caller to easily inspect the response and determine the immediate next step for the user interface.



**quiz_chain.py**
  run_quiz_chain(
    student_id: str,
    course: str,
    topic: str,
    weak_areas: list[str],  # empty list = broad retrieval (pre-test / no history)
    store: SupabaseStore,
    llm: BaseChatModel,
 ) -> Any:
   -> Generates a 10-question, three-level assessment quiz grounded in retrieved
    course material for the given student, course, and topic.

**eval_chain.py**
  run_eval_chain(
    student_id: str,
    topic: str,
    quiz_phase: str,
    quiz_id: str,
    llm: BaseChatModel,
    simulated_date: str = None,
) -> Any:
   -> Grades a submitted quiz, updates the learner profile, and returns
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

**notes_chain.py**
  run_notes_chain(
    student_id: str,
    topic_map: Dict[str, List[Document]],
    current_topic: str,
    weak_topics: List[str],
    strong_topics: List[str],
    course: str,
    learning_pace: str,
    llm: BaseChatModel,
    embedder: HuggingFaceEmbeddings,
    store: SupabaseStore,
) -> Any:
  -> Generate personalised condensed study notes for a student's topic,
    construct a PDF, re-ingest it into Supabase.
  

**qa_chain.py — 6 functions updated**

  _query_ltm(student_id: str, question: str) -> str
    → Queries ltm_memories table relevant to the current question
    → Loads all memories for the student then applies the same keyword filter as the original InMemoryStore version. Supabase is the persistence layer;
    no in-memory store is involved.

  _update_ltm(llm: BaseChatModel, question: str, answer: str, student_id: str) -> dict
    → inserts extracted memories from student's prompt 
    directly to supabase
    → Non-fatal per-memory: logs failures but continues

  _load_stm(student_id, convo_name) -> dict
    → Queries chats table by user_id + name
    → Returns {chat_id, summary, turn_count} (chat_id=None if new convo)

  _save_stm(student_id, convo_name, state, topic_id=None) -> None
    → UPDATE if state["chat_id"] exists, INSERT if not
    → topic_id required for INSERT (chats.topic_id is non-nullable FK)
    → Mutates state["chat_id"] in-place on first insert

  list_conversations(student_id) -> List[str]
    → Queries chats table, returns name strings ordered by created_at

  view_ltm(student_id) -> str
    → Queries ltm_memories directly (no InMemoryStore needed)
    → Returns formatted numbered list string

  run_qa_chain(student_id: str, chat_id: str, from_condensed_notes: bool, store: SupabaseStore, llm: BaseChatModel, learning_pace: str, current_topic: str, course: str = None) -> Any:
    Main QA entry point. Handles the full STM + LTM + retrieval + generation pipeline.
    The student's question is read from the last human message in chats.messages.
    The router is responsible for appending the human message to chats.messages
    BEFORE calling this chain. This chain appends the assistant message AFTER
    generating the answer.
---

## Approach to Building Routers

Build endpoint groups UI-screen by UI-screen. Each UI screen maps to one router file.

Router pattern:
  - Each router file in app/routers/ with its own APIRouter(prefix=..., tags=[...])
  - Registered in app/main.py via app.include_router(...)
  - All protected routes use `Depends(get_current_user)` — never trust user_id from body
  - Role gating uses `Depends(require_paid)` where needed
  - All chain calls are in routers (chains are pure functions — no FastAPI inside them)
  - Router is responsible for: DB lookups (topic_id, note_id), calling the chain,
    writing token_history, returning structured responses

Pydantic convention:
  - Request bodies → schemas/{domain}.py
  - Structured Pydantic response models for all chain endpoints
  - SuccessResponse from schemas/common.py for simple CRUD responses
  - Tag Swagger groups by screen: "Courses", "Topics", "Notes", "Quiz", "Chat", "Eval", "Profile"

DB write pattern for chain endpoints:
  1. Validate user owns the resource (query by id + user_id)
  2. Create any prerequisite DB rows (e.g. notes row before adding chunks)
  3. Call chain with note_id / topic_id / store
  4. Write token_history row from response.usage_metadata
  5. Return structured response

Auth pattern in every protected route:
  current_user = Depends(get_current_user)
  user_id = current_user["user_id"]

Soft delete: never needed post-auth. user_id filter is sufficient.

---

## Routers Still to Build (UI by UI)

  🔲 Dashboard router      (Dashboard UI)
  🔲 Library router         (Library UI -- contains courses and topics associated with them)
  🔲 AI workspace router    (For reading uploaded notes and condensed notes in the pdf viewer on the UI. Also, chatting with the AI in the dedicated section on the topic you are currently studying; this is where qa chain comes into play)
  🔲 quiz router        — /quiz     (Quiz UI — wraps handle_quiz_request; Renders the quiz questions to students then shows them their results after they submit plus the feedback gotten from the eval chain)
  🔲 Analytics router   — /analytics (Shows learner profile + token history + set learning pace)

Next session: describe the first UI screen (recommend starting with
courses → topics since they're pure CRUD and have no chain dependencies).
Chain routers come after. The user will describe them in sufficient depth 
for your understanding before you code anything

---

## Environment Variables Required

SUPABASE_URL          — Project Settings → API → Project URL
SUPABASE_SERVICE_KEY  — Project Settings → API → service_role key (Reveal)
JWT_SECRET_KEY        — generate with: openssl rand -hex 32
ACCESS_TOKEN_EXPIRE_MINUTES — default 1440 (24h)
UNSTRUCT_API_KEY      — Unstructured API key (for data_ingestion.py)
UNSTRUCT_API_URL      — Unstructured API URL

---

## Key Design Decisions (preserve these)

1. Service role key only — all RLS is RESTRICTIVE/USING(false), anon/auth blocked
2. Custom JWT — bcrypt + python-jose, NOT Supabase Auth
3. Soft delete on users only — all other deletes are hard (cascade)
4. deleted_at filter ONLY at login — all downstream queries use user_id
5. note_id flows from router → chain (router creates notes row, passes id)
6. topic_id flows from router → chain (router resolves title → id, passes it)
7. SupabaseStore wraps student_id + embedder — no per-collection concept
8. BGE prefix applied in retriever.py Phase 1, not in embeddings.py
9. Batched inserts (50/batch) for document_chunks