"""
qa_chain.py
===========
Chat-aware, rate-limit-aware QA chain for CogniLearn.

Memory architecture:
    STM — running summary stored in chats.stm_summary + chats.stm_turn_count
    LTM — semantic memories stored in ltm_memories table (append-only rows)

Entry points:
    list_conversations(student_id)  → list of saved chat records
    run_qa_chain(...)               → main QA entry point (@token_guard)
    view_ltm(student_id)            → human-readable LTM dump string

Storage — Supabase only, no local files:
    chats.messages         ← full message history (jsonb array)
    chats.stm_summary      ← running compressed summary
    chats.stm_turn_count   ← turn counter
    ltm_memories.value     ← one row per extracted long-term memory

Question source:
    The student's question is read from the last human message in
    chats.messages. The router appends the human message before calling
    this chain. This chain appends the assistant message after generating.

Rate limiting mirrors all other chains:
    USE_GEMINI = False  →  local Ollama, no delays, rate-limit handling off.
    USE_GEMINI = True   →  Gemini API, RPM backoff active.

NOTE on LangMem imports:
    Assumed package: pip install langmem
    If your installed version differs, adjust the import marked [LANGMEM IMPORT]
    below. All LangMem calls are isolated to _update_ltm() so fixes are localised.
    InMemoryStore (LangGraph) is no longer used — LTM persists directly to Supabase.
"""

import json
import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Dict, Iterator, List, Optional, Tuple

from json_repair import repair_json
from langchain_core.documents import Document
from langchain_core.language_models import BaseChatModel
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.output_parsers import JsonOutputParser

# ── [LANGMEM IMPORT] ──────────────────────────────────────────────────────────
# Adjust this line if your langmem version exposes a different API.
from langmem import create_memory_manager  # LTM extraction only
# ─────────────────────────────────────────────────────────────────────────────

from app.database import supabase
from app.agent.rag.retrieval.retriever import get_semantic_chunks
from app.agent.rag.ingestion.vector_store import SupabaseStore
from app.services.token_service import token_guard, get_tokens_remaining, deduct_tokens
from app.agent.rag.prompts import (
    REFORMULATION_PROMPT,
    QA_PROMPT_MAP,
    GROUNDING_INSTRUCTION_CONTEXT,
    GROUNDING_INSTRUCTION_GENERAL,
)

# ─────────────────────────────────────────────────────────────────────────────
# DIAGNOSTIC ONLY — timing instrumentation to find where turn latency goes.
# Pure logging, no behavior change. Safe to delete entirely once we've
# identified the bottleneck; nothing else in this file depends on it.
# ─────────────────────────────────────────────────────────────────────────────

from contextlib import contextmanager


@contextmanager
def _timed_step(label: str):
    start = time.perf_counter()
    try:
        yield
    finally:
        elapsed = time.perf_counter() - start
        print(f"[timing] {label}: {elapsed:.2f}s")


logging.basicConfig(level=logging.INFO)


# ─────────────────────────────────────────────────────────────────────────────
# MODULE-LEVEL CONFIG
# ─────────────────────────────────────────────────────────────────────────────

USE_GEMINI: bool = True

_REQUEST_DELAY_SECONDS: int = 2
_RPM_BACKOFF_SECONDS: list[int] = [5, 15, 45]
_MAX_RATE_LIMIT_RETRIES: int = 3
_MAX_QA_RETRIES: int = 2

# Max token buffer before ConversationSummaryBufferMemory starts summarising.
_STM_MAX_TOKEN_LIMIT: int = 600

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
        self.kind = kind


# ─────────────────────────────────────────────────────────────────────────────
# _SyntheticResponse
# ─────────────────────────────────────────────────────────────────────────────


class _SyntheticResponse:
    """
    Wraps qa_chain output for token_guard compatibility.

    Attributes:
        content (dict): Keys — answer, source_pages, chat_id, grounded, ltm_usage.
        usage_metadata (dict): Accumulated token counts for QA + STM + reformulation.
                               LangMem's internal calls are reported separately in
                               content["ltm_usage"] for the router to deduct manually.
    """

    def __init__(self, content: dict, usage_metadata: dict):
        self.content = content
        self.usage_metadata = usage_metadata


# ─────────────────────────────────────────────────────────────────────────────
# PRIVATE HELPERS — rate limit + token utils
# ─────────────────────────────────────────────────────────────────────────────


def _classify_rate_error(e: Exception) -> str:
    """
    Classifies a rate-limit exception by inspecting its message string.

    Returns:
        "rpd"   — daily quota exceeded.
        "rpm"   — requests-per-minute limit hit.
        "other" — unrecognised.
    """
    msg = str(e).lower()
    if "daily" in msg or "quota" in msg:
        return "rpd"
    if "429" in msg or "rate" in msg or "resource_exhausted" in msg:
        return "rpm"
    return "other"


def _accumulate_tokens(base: dict, new: dict) -> dict:
    """
    Merges two usage_metadata dicts by summing integer token counts.
    Non-integer values (e.g. nested dicts like input_token_details) are skipped.

    Example:
        >>> _accumulate_tokens({"input_tokens": 300}, {"input_tokens": 210})
        {"input_tokens": 510}
    """
    result = dict(base)
    for key, value in new.items():
        if not isinstance(value, int):
            continue
        result[key] = result.get(key, 0) + value
    return result


# ─────────────────────────────────────────────────────────────────────────────
# PRIVATE HELPERS — formatting
# ─────────────────────────────────────────────────────────────────────────────


def _format_history(conversation_history: List[Dict]) -> str:
    """
    Formats a conversation history list into a plain string for prompt injection.

    Args:
        conversation_history: List of {"role": "human"|"assistant", "content": str}.

    Returns:
        Multi-line string with labelled turns.

    Example:
        >>> _format_history([{"role": "human", "content": "What is recursion?"}])
        "Student: What is recursion?"
    """
    lines = []
    for turn in conversation_history:
        role = "Student" if turn["role"] == "human" else "Assistant"
        content = turn.get("content", "").strip()
        lines.append(f"{role}: {content}")
    return "\n".join(lines)


def _format_chunks(chunks: List[Document]) -> str:
    """
    Formats retrieved chunks into a numbered context block for the QA prompt.

    Args:
        chunks: List of LangChain Document objects.

    Returns:
        Numbered string of chunk contents, or empty string if no chunks.

    Example:
        >>> _format_chunks([Document(page_content="Merge sort divides arrays.")])
        "1. Merge sort divides arrays."
    """
    if not chunks:
        return ""
    return "\n".join(f"{i + 1}. {doc.page_content}" for i, doc in enumerate(chunks))


def _extract_source_pages(chunks: List[Document]) -> List[int]:
    """
    Extracts and deduplicates page numbers from chunk metadata.

    Args:
        chunks: List of LangChain Document objects with metadata.

    Returns:
        Sorted list of unique page numbers. Empty list if none found.

    Example:
        >>> _extract_source_pages([Document(metadata={"page_number": 4})])
        [4]
    """
    pages = set()
    for doc in chunks:
        page = doc.metadata.get("page_number")
        if isinstance(page, int):
            pages.add(page)
    return sorted(pages)


# ─────────────────────────────────────────────────────────────────────────────
# PRIVATE HELPERS — STM (Supabase)
# ─────────────────────────────────────────────────────────────────────────────


def _load_chat(student_id: str, chat_id: str) -> dict:
    """
    Loads the full chat record for a given chat_id from Supabase.

    Returns a dict with keys: messages (list), stm_summary (str),
    stm_turn_count (int).

    Args:
        student_id: Scoped to prevent cross-user reads.
        chat_id:    UUID of the chats row.

    Returns:
        Dict: {"messages": list, "stm_summary": str, "stm_turn_count": int}

    Raises:
        ValueError:   If the chat is not found.
        RuntimeError: If the Supabase query fails.

    Example:
        >>> chat = _load_chat("student_42", "chat-uuid")
        [qa_chain] Chat loaded — 4 message(s), 3 turns summarised.
    """
    try:
        result = (
            supabase.table("chats")
            .select("messages, stm_summary, stm_turn_count")
            .eq("id", chat_id)
            .eq("user_id", student_id)
            .single()
            .execute()
        )

        if not result.data:
            raise ValueError(f"Chat '{chat_id}' not found for student '{student_id}'.")

        data = result.data
        messages = data.get("messages") or []
        stm_summary = data.get("stm_summary") or ""
        stm_turn_count = data.get("stm_turn_count") or 0

        print(
            f"[qa_chain] Chat loaded — "
            f"{len(messages)} message(s), {stm_turn_count} turns summarised."
        )
        return {
            "messages": messages,
            "stm_summary": stm_summary,
            "stm_turn_count": stm_turn_count,
        }

    except ValueError:
        raise
    except Exception as e:
        raise RuntimeError(
            f"Failed to load chat '{chat_id}' for student '{student_id}'. Error: {e}"
        ) from e


def _save_chat(
    chat_id: str,
    messages: list,
    updated_summary: str,
    updated_turn_count: int,
) -> None:
    """
    Writes the updated messages array and STM state back to the chats row.

    Called once at the end of each QA turn after the assistant message has
    been appended to the messages list.

    Args:
        chat_id:             UUID of the chats row.
        messages:            Full updated messages list including the new AI message.
        updated_summary:     New STM summary string after folding in this turn.
        updated_turn_count:  Incremented turn count.

    Raises:
        RuntimeError: If the Supabase update fails.
    """
    try:
        supabase.table("chats").update(
            {
                "messages": messages,
                "stm_summary": updated_summary,
                "stm_turn_count": updated_turn_count,
                "updated_at": datetime.utcnow().isoformat(),
            }
        ).eq("id", chat_id).execute()

        print(
            f"[qa_chain] Chat saved — "
            f"{len(messages)} message(s), {updated_turn_count} turns summarised."
        )

    except Exception as e:
        raise RuntimeError(f"Failed to save chat '{chat_id}'. Error: {e}") from e


def _extract_last_human_message(messages: list) -> Optional[str]:
    """
    Extracts the content of the last message with role "human" from the messages list.

    Args:
        messages: List of {"role": str, "content": str} dicts from chats.messages.

    Returns:
        The content string of the last human message, or None if none found.

    Example:
        >>> _extract_last_human_message([
        ...     {"role": "human",     "content": "What is recursion?"},
        ...     {"role": "assistant", "content": "Recursion is..."},
        ...     {"role": "human",     "content": "Can you give an example?"},
        ... ])
        "Can you give an example?"
    """
    for msg in reversed(messages):
        if msg.get("role") == "human":
            return msg.get("content", "").strip()
    return None


def _is_transient_connection_error(e: Exception) -> bool:
    """
    Detects dropped/reset connections to the LLM provider (e.g. Vertex/Gemini
    endpoint closing a socket mid-request) — distinct from rate-limit errors,
    which are handled separately via _classify_rate_error.
    """
    error_text = str(e)
    transient_markers = (
        "ConnectError",
        "UNEXPECTED_EOF_WHILE_READING",
        "Connection reset",
        "RemoteProtocolError",
        "ReadTimeout",
        "ConnectTimeout",
    )
    return type(e).__name__ in transient_markers or any(
        marker in error_text for marker in transient_markers
    )


# ─────────────────────────────────────────────────────────────────────────────
# PRIVATE HELPERS — STM summary
# ─────────────────────────────────────────────────────────────────────────────


def _update_stm_summary(
    old_summary: str,
    question: str,
    answer: str,
    llm: BaseChatModel,
) -> str:
    """
    Produces an updated running summary by folding the latest exchange
    into the existing summary using the LLM.

    If there is no prior summary, the first exchange is summarised from scratch.

    Args:
        old_summary: The current running summary string. Empty on first turn.
        question:    The student's question for this turn.
        answer:      The assistant's response for this turn.
        llm:         Language model used for summarisation.

    Returns:
        Updated summary string representing the full conversation so far.

    Raises:
        RuntimeError: If summarisation fails unexpectedly.
    """
    _UPDATE_SUMMARY_PROMPT = ChatPromptTemplate.from_messages(
        [
            (
                "system",
                """You are maintaining a running summary of a tutoring conversation between a student and an AI assistant.

            You will receive:
            - The existing summary of the conversation so far (may be empty if this is the first turn)
            - The latest exchange (student question + assistant answer)

            Your job: produce an updated summary that captures the full conversation so far, including this new exchange.

            Rules:
            - Write in third person ("The student asked...", "The assistant explained...")
            - Be concise but complete — preserve key concepts, misconceptions, and breakthroughs
            - Do not lose important context from the old summary
            - Do not add information that wasn't in the conversation

            Respond with ONLY the updated summary string. No preamble, no formatting.""",
            ),
            (
                "human",
                """Existing Summary:
            {old_summary}

            Latest Exchange:
            Student: {question}
            Assistant: {answer}""",
            ),
        ]
    )

    chain = _UPDATE_SUMMARY_PROMPT | llm

    try:
        response = chain.invoke(
            {
                "old_summary": old_summary or "No prior conversation.",
                "question": question,
                "answer": answer,
            }
        )
        updated_summary = response.content.strip()
        print(f"[qa_chain] STM summary updated ({len(updated_summary)} chars).")
        return updated_summary

    except Exception as e:
        raise RuntimeError(
            f"STM summary update failed. Error type: {type(e).__name__}. Error: {e}"
        ) from e


# ─────────────────────────────────────────────────────────────────────────────
# PRIVATE HELPERS — LTM (Supabase)
# ─────────────────────────────────────────────────────────────────────────────


def _query_ltm(student_id: str, question: str) -> str:
    """
    Searches ltm_memories for memories relevant to the current question.

    Loads all memories for the student then applies the same keyword filter
    as the original InMemoryStore version. Supabase is the persistence layer;
    no in-memory store is involved.

    Args:
        student_id: Used to scope the query to this student's memories.
        question:   The student's current question.

    Returns:
        Numbered string of relevant memories, or "" if none found.

    Example:
        >>> ctx = _query_ltm("student_42", "What is Big-O notation?")
        "1. Student previously confused O(n) with O(n²) when describing bubble sort."
    """
    try:
        result = (
            supabase.table("ltm_memories")
            .select("value")
            .eq("user_id", student_id)
            .execute()
        )

        memories = [row["value"] for row in (result.data or []) if row.get("value")]

        if not memories:
            print(f"[qa_chain] LTM: store is empty for student '{student_id}'.")
            return ""

        # Basic relevance filter — check if any question keywords appear in memory content
        question_words = set(question.lower().split())
        relevant = [
            mem
            for mem in memories
            if any(word in mem.lower() for word in question_words if len(word) > 3)
        ]

        if not relevant:
            print(f"[qa_chain] LTM: no relevant memories for this question.")
            return ""

        lines = [f"{i + 1}. {mem}" for i, mem in enumerate(relevant)]
        print(f"[qa_chain] LTM: {len(relevant)} relevant memory/memories retrieved.")
        return "\n".join(lines)

    except Exception as e:
        print(f"[qa_chain] LTM query failed (non-fatal). Error: {e}")
        return ""


def _update_ltm(
    llm: BaseChatModel,
    question: str,
    answer: str,
    student_id: str,
) -> dict:
    """
    Passes the current exchange to create_memory_manager for extraction,
    then writes any extracted memories directly into ltm_memories (Supabase).

    Extraction logic (LangMem) is unchanged. Only the persistence layer changed:
    InMemoryStore + JSON file → direct Supabase inserts.

    Args:
        llm:        Language model used by LangMem for memory extraction.
        question:   The student's question for this turn.
        answer:     The assistant's response for this turn.
        student_id: Used as user_id on each inserted ltm_memories row.

    Returns:
        Empty dict — LangMem 0.0.30 does not expose usage_metadata.

    Example:
        >>> usage = _update_ltm(llm, "Why is quicksort slow?", "...", "student_42")
        [qa_chain] LTM: 1 new memory/memories extracted and saved.
    """
    try:
        manager = create_memory_manager(
            llm,
            instructions="""You are tracking long-term facts about a STUDENT for a personalised tutoring system.

                Extract and store ONLY information about the student themselves:
                - Misconceptions or incorrect beliefs the student has demonstrated 
                - Learning preferences the student has expressed (e.g. dislike of analogies)
                - Persistent confusion patterns across the conversation

                DO NOT store:
                - Factual content from the assistant's explanations
                - Definitions, descriptions, or summaries of topics
                - Any information that is about the subject matter rather than the student
                - Inferences or assumptions about the student not directly evidenced in their message

                If the exchange contains nothing genuinely about the student's learning state, extract nothing.""",
        )

        conversation = [
            {"role": "user", "content": question},
            {"role": "assistant", "content": answer},
        ]

        results = manager.invoke({"messages": conversation})

        print(f"[qa_chain] LTM raw manager output: {results}")

        if not results:
            print(f"[qa_chain] LTM: no memories extracted from this exchange.")
            return {}

        new_count = 0

        for item in results:
            # ExtractedMemory(id=..., content=Memory(content='...'))
            raw = item.content if hasattr(item, "content") else item
            content = raw.content if hasattr(raw, "content") else str(raw)

            if content and content.strip():
                supabase.table("ltm_memories").insert(
                    {
                        "id": str(uuid.uuid4()),
                        "user_id": student_id,
                        "value": content.strip(),
                    }
                ).execute()
                new_count += 1

        if new_count > 0:
            print(
                f"[qa_chain] LTM: {new_count} new memory/memories extracted and saved."
            )
        else:
            print(f"[qa_chain] LTM: manager ran but extracted nothing worth storing.")

        return {}

    except Exception as e:
        print(f"[qa_chain] LTM update failed (non-fatal). Error: {e}")
        return {}


# ─────────────────────────────────────────────────────────────────────────────
# PRIVATE HELPERS — question reformulation + QA LLM call
# ─────────────────────────────────────────────────────────────────────────────


def _reformulate_question(
    llm: BaseChatModel,
    question: str,
    stm_summary: str,
) -> Tuple[str, dict]:
    """
    Reformulates the student's question into a standalone, context-aware string
    using the STM summary as conversation context.

    If stm_summary is empty the question is returned unchanged without an LLM call.

    Args:
        llm:         Language model instance.
        question:    The student's raw question.
        stm_summary: Compressed conversation context from STM.

    Returns:
        Tuple of (reformulated_question_string, usage_metadata_dict).

    Raises:
        RateLimitExhaustedError: If rate limit retries are exhausted.
        RuntimeError:            If reformulation fails after all retries.
    """
    if not stm_summary:
        return question, {}

    reformulation_template = ChatPromptTemplate.from_template(REFORMULATION_PROMPT)
    chain = reformulation_template | llm
    rpm_attempt = 0

    while rpm_attempt <= _MAX_RATE_LIMIT_RETRIES:
        try:
            response = chain.invoke({"question": question, "history": stm_summary})
            usage_metadata = response.usage_metadata or {}
            reformulated = response.content.strip().strip('"')

            if not reformulated:
                print(
                    "[qa_chain] Reformulation returned empty string — using original question."
                )
                return question, {
                    k: v for k, v in usage_metadata.items() if isinstance(v, int)
                }

            print(f"[qa_chain] Question reformulated.")
            return reformulated, {
                k: v for k, v in usage_metadata.items() if isinstance(v, int)
            }

        except Exception as e:
            kind = _classify_rate_error(e)

            if kind == "rpd":
                raise RateLimitExhaustedError(
                    kind="rpd",
                    message=f"Daily quota exhausted during question reformulation. Error: {e}",
                ) from e

            if kind == "rpm":
                if rpm_attempt >= _MAX_RATE_LIMIT_RETRIES:
                    raise RateLimitExhaustedError(
                        kind="rpm",
                        message=f"RPM retries exhausted during reformulation. Error: {e}",
                    ) from e
                backoff = _RPM_BACKOFF_SECONDS[
                    min(rpm_attempt, len(_RPM_BACKOFF_SECONDS) - 1)
                ]
                print(
                    f"[qa_chain] RPM hit during reformulation. Backing off {backoff}s."
                )
                time.sleep(backoff)
                rpm_attempt += 1
                continue

            # Non-rate-limit error — fall back to original question
            print(
                f"[qa_chain] Reformulation failed (non-fatal): {e}. Using original question."
            )
            return question, {}

    return question, {}


# ─────────────────────────────────────────────────────────────────────────────
# PHASE 2 ADDITION — run independent steps concurrently instead of sequentially
# ─────────────────────────────────────────────────────────────────────────────


def _run_ltm_and_reformulation_parallel(
    student_id: str,
    question: str,
    stm_summary: str,
    llm: BaseChatModel,
) -> Tuple[str, str, dict]:
    """
    Runs _query_ltm and _reformulate_question at the same time instead of
    one after another.

    These two calls don't depend on each other's output — _query_ltm only
    needs the raw question, _reformulate_question only needs the raw
    question + stm_summary — so overlapping them takes roughly as long as
    whichever one is slower, instead of the sum of both.

    IMPORTANT: nothing is skipped, cached, or reused here. Both calls still
    run in full, every single turn, exactly as before. This only changes
    *when* they run relative to each other — it is a pure latency change,
    not a retrieval-correctness change.

    Returns:
        (ltm_context, reformulated_question, reform_usage)
    """

    def _do_ltm():
        return _query_ltm(student_id, question)

    def _do_reform():
        if not stm_summary:
            print("[qa_chain] No STM context — reformulation skipped.")
            return _reformulate_question(llm, question, stm_summary)
        if USE_GEMINI:
            time.sleep(_REQUEST_DELAY_SECONDS)
        return _reformulate_question(llm, question, stm_summary)

    with ThreadPoolExecutor(max_workers=2) as executor:
        ltm_future = executor.submit(_do_ltm)
        reform_future = executor.submit(_do_reform)

        # .result() re-raises any exception from that thread here, exactly
        # as if the call had been made directly — error behavior is
        # unchanged, only the timing is.
        ltm_context = ltm_future.result()
        reformulated_question, reform_usage = reform_future.result()

    return ltm_context, reformulated_question, reform_usage


def _call_qa_llm(
    llm: BaseChatModel,
    question: str,
    stm_summary: str,
    ltm_context: str,
    chunks: List[Document],
    learning_pace: str,
    current_topic: str,
) -> Tuple[dict, dict]:
    """
    Calls the main QA LLM with the full enriched prompt context.

    Injects STM summary and LTM context as labelled sections above the source
    material block. Both sections are omitted from the prompt if empty.

    Args:
        llm:           Language model instance.
        question:      Reformulated (or original) question string.
        stm_summary:   Compressed conversation context. Empty string → omitted.
        ltm_context:   Relevant past memories string. Empty string → omitted.
        chunks:        Retrieved semantic chunks.
        learning_pace: "slow" | "average" | "fast" — controls explanation depth.
        current_topic: Topic label for the QA prompt.

    Returns:
        Tuple of (result_dict, usage_metadata_dict).
        result_dict keys: "answer" (str), "grounded" (bool).

    Raises:
        RateLimitExhaustedError: If rate limit retries are exhausted.
        RuntimeError:            If parsing fails after all retries.
    """
    parser = JsonOutputParser()
    prompt_string = QA_PROMPT_MAP.get(learning_pace, QA_PROMPT_MAP["average"])
    # The below turns the prompt into a Runnable
    prompt_template = ChatPromptTemplate.from_template(prompt_string)
    chain = prompt_template | llm

    # Build optional memory context block to prepend to the prompt
    memory_context_parts = []
    if stm_summary:
        memory_context_parts.append(
            f"[Conversation Summary — what has been discussed so far]\n{stm_summary}"
        )
    if ltm_context:
        memory_context_parts.append(
            f"[Prior Knowledge — relevant concepts this student has encountered before]\n{ltm_context}"
        )
    memory_context_block = "\n\n".join(memory_context_parts)

    grounding_instruction = (
        GROUNDING_INSTRUCTION_CONTEXT if chunks else GROUNDING_INSTRUCTION_GENERAL
    )
    formatted_chunks = _format_chunks(chunks)
    print(formatted_chunks)

    rpm_attempt = 0

    while rpm_attempt <= _MAX_RATE_LIMIT_RETRIES:
        parse_attempt = 0
        raw_response = None

        while parse_attempt < _MAX_QA_RETRIES:
            try:
                raw_response = chain.invoke(
                    {
                        "question": question,
                        "context": formatted_chunks,
                        "topic": current_topic,
                        "grounding_instruction": grounding_instruction,
                        "memory_context": memory_context_block,
                    }
                )
                usage_metadata = {
                    k: v
                    for k, v in (raw_response.usage_metadata or {}).items()
                    if isinstance(v, int)
                }

                # Primary parse
                try:
                    result = parser.parse(raw_response.content)
                    print(
                        f"[qa_chain] QA LLM call succeeded. Grounded: {result.get('grounded')}"
                    )
                    return result, usage_metadata

                except Exception as parse_err:
                    print(
                        f"[qa_chain] QA parse failed (attempt {parse_attempt + 1}/{_MAX_QA_RETRIES}). "
                        f"Trying json_repair. Error: {parse_err}"
                    )
                    try:
                        repaired = repair_json(raw_response.content)
                        result = json.loads(repaired)
                        print(f"[qa_chain] json_repair succeeded.")
                        return result, usage_metadata
                    except Exception as repair_err:
                        print(
                            f"[qa_chain] json_repair failed (attempt {parse_attempt + 1}/{_MAX_QA_RETRIES}). "
                            f"Error: {repair_err}"
                        )
                        parse_attempt += 1

            except Exception as e:
                kind = _classify_rate_error(e)

                if kind == "rpd":
                    raise RateLimitExhaustedError(
                        kind="rpd",
                        message=f"Daily quota exhausted during QA LLM call. Error: {e}",
                    ) from e

                if kind == "rpm":
                    if rpm_attempt >= _MAX_RATE_LIMIT_RETRIES:
                        raise RateLimitExhaustedError(
                            kind="rpm",
                            message=f"RPM retries exhausted during QA LLM call. Error: {e}",
                        ) from e
                    backoff = _RPM_BACKOFF_SECONDS[
                        min(rpm_attempt, len(_RPM_BACKOFF_SECONDS) - 1)
                    ]
                    print(
                        f"[qa_chain] RPM hit. Backing off {backoff}s (attempt {rpm_attempt + 1})."
                    )
                    time.sleep(backoff)
                    rpm_attempt += 1
                    break  # restart outer loop

                # NEW: transient connection drop — retry a few times with a
                # short fixed backoff before giving up. This is what was
                # missing: previously any ConnectError/SSL EOF raised
                # immediately with zero retries.
                if _is_transient_connection_error(e):
                    if rpm_attempt >= _MAX_RATE_LIMIT_RETRIES:
                        raise RuntimeError(
                            f"Connection to LLM provider kept failing after "
                            f"{_MAX_RATE_LIMIT_RETRIES} retries. "
                            f"Error type: {type(e).__name__}. Error: {e}"
                        ) from e
                    backoff = 2  # short fixed delay — this is a dropped
                    # socket, not a quota limit, so no need
                    # for the longer RPM backoff ladder
                    print(
                        f"[qa_chain] Transient connection error "
                        f"({type(e).__name__}). Retrying in {backoff}s "
                        f"(attempt {rpm_attempt + 1})."
                    )
                    time.sleep(backoff)
                    rpm_attempt += 1
                    break

                raise RuntimeError(
                    f"Unexpected error during QA LLM call. "
                    f"Error type: {type(e).__name__}. Error: {e}"
                ) from e

        else:
            raise RuntimeError(
                f"Failed to parse QA response after {_MAX_QA_RETRIES} parse attempts. "
                f"Raw response: {raw_response.content if raw_response else 'None'}"
            )

    raise RateLimitExhaustedError(
        kind="rpm", message="RPM retries exhausted during QA LLM call."
    )


# ─────────────────────────────────────────────────────────────────────────────
# PHASE 1 ADDITION — streaming counterparts to _call_qa_llm / run_qa_chain
# ─────────────────────────────────────────────────────────────────────────────


def _extract_streaming_answer_fragment(buffer: str) -> str:
    """
    Best-effort extraction of the (possibly still-growing) "answer" string
    out of a partial/incomplete JSON blob, so it can be shown to the user
    while the model is still generating. Does NOT validate or parse the
    full JSON — that still happens, unchanged, once the stream completes
    (see _call_qa_llm_stream). Purely a "reveal early" helper.

    Returns "" if the "answer" key / its opening quote hasn't arrived yet.
    """
    key_pos = buffer.find('"answer"')
    if key_pos == -1:
        return ""
    colon_pos = buffer.find(":", key_pos)
    if colon_pos == -1:
        return ""

    i = colon_pos + 1
    while i < len(buffer) and buffer[i] in " \t\n\r":
        i += 1
    if i >= len(buffer) or buffer[i] != '"':
        return ""
    i += 1  # past opening quote

    out = []
    while i < len(buffer):
        ch = buffer[i]
        if ch == "\\":
            if i + 1 >= len(buffer):
                break  # incomplete escape — wait for next chunk
            nxt = buffer[i + 1]
            escape_map = {
                "n": "\n",
                "t": "\t",
                "r": "\r",
                '"': '"',
                "\\": "\\",
                "/": "/",
                "b": "\b",
                "f": "\f",
            }
            if nxt in escape_map:
                out.append(escape_map[nxt])
                i += 2
                continue
            if nxt == "u":
                if i + 6 <= len(buffer):
                    try:
                        out.append(chr(int(buffer[i + 2 : i + 6], 16)))
                        i += 6
                        continue
                    except ValueError:
                        break
                break  # incomplete \uXXXX — wait for more
            break
        if ch == '"':
            break  # unescaped closing quote — string is complete
        out.append(ch)
        i += 1

    return "".join(out)


def _call_qa_llm_stream(
    llm: BaseChatModel,
    question: str,
    stm_summary: str,
    ltm_context: str,
    chunks: List[Document],
    learning_pace: str,
    current_topic: str,
) -> Iterator[dict]:
    """
    Streaming counterpart to _call_qa_llm. Same prompt, same inputs, same
    final JSON contract — the model is still asked for
    {"answer": ..., "grounded": ...} and that JSON is still parsed with the
    same parser + json_repair fallback used elsewhere in this file, so
    nothing downstream that reads the parsed result changes.

    The only difference is delivery: this consumes the LLM's token stream
    and yields incremental slices of the "answer" field as they become
    readable, instead of blocking until the full response is generated.

    Yields:
        {"type": "delta", "text": <new text since last delta>}  0+ times
        {"type": "final", "result": {...}, "usage": {...}}       exactly once

    Retry behavior (narrower than _call_qa_llm, deliberately):
        - RPM / transient errors retry with the same backoff ladder, but
          ONLY before any delta has reached the caller. Once content is on
          screen, a dropped connection ends the stream rather than
          restarting the LLM call and showing a confusing "rewind".
        - If JSON parse AND json_repair both fail (pre-existing rare edge
          case), instead of raising we fall back to the text already
          extracted and shown on screen, with grounded = bool(chunks) —
          so an answer the user already saw isn't discarded.
    """
    parser = JsonOutputParser()
    prompt_string = QA_PROMPT_MAP.get(learning_pace, QA_PROMPT_MAP["average"])
    prompt_template = ChatPromptTemplate.from_template(prompt_string)
    chain = prompt_template | llm

    memory_context_parts = []
    if stm_summary:
        memory_context_parts.append(
            f"[Conversation Summary — what has been discussed so far]\n{stm_summary}"
        )
    if ltm_context:
        memory_context_parts.append(
            f"[Prior Knowledge — relevant concepts this student has encountered before]\n{ltm_context}"
        )
    memory_context_block = "\n\n".join(memory_context_parts)

    grounding_instruction = (
        GROUNDING_INSTRUCTION_CONTEXT if chunks else GROUNDING_INSTRUCTION_GENERAL
    )
    formatted_chunks = _format_chunks(chunks)

    inputs = {
        "question": question,
        "context": formatted_chunks,
        "topic": current_topic,
        "grounding_instruction": grounding_instruction,
        "memory_context": memory_context_block,
    }

    rpm_attempt = 0
    any_delta_yielded = False

    while rpm_attempt <= _MAX_RATE_LIMIT_RETRIES:
        raw_text = ""
        revealed_so_far = ""
        usage_metadata: dict = {}

        try:
            for chunk in chain.stream(inputs):
                piece = chunk.content or ""
                raw_text += piece

                chunk_usage = getattr(chunk, "usage_metadata", None)
                if chunk_usage:
                    usage_metadata = {
                        k: v for k, v in chunk_usage.items() if isinstance(v, int)
                    }

                revealed = _extract_streaming_answer_fragment(raw_text)
                if len(revealed) > len(revealed_so_far):
                    delta = revealed[len(revealed_so_far) :]
                    revealed_so_far = revealed
                    any_delta_yielded = True
                    yield {"type": "delta", "text": delta}

        except Exception as e:
            kind = _classify_rate_error(e)

            if any_delta_yielded:
                raise  # content already shown — don't retry, just end

            if kind == "rpd":
                raise RateLimitExhaustedError(
                    kind="rpd",
                    message=f"Daily quota exhausted during streaming QA LLM call. Error: {e}",
                ) from e

            if kind == "rpm" or _is_transient_connection_error(e):
                if rpm_attempt >= _MAX_RATE_LIMIT_RETRIES:
                    raise RateLimitExhaustedError(
                        kind="rpm",
                        message=f"Retries exhausted during streaming QA LLM call. Error: {e}",
                    ) from e
                backoff = (
                    _RPM_BACKOFF_SECONDS[
                        min(rpm_attempt, len(_RPM_BACKOFF_SECONDS) - 1)
                    ]
                    if kind == "rpm"
                    else 2
                )
                print(
                    f"[qa_chain] Streaming call failed pre-content ({kind}). Retrying in {backoff}s."
                )
                time.sleep(backoff)
                rpm_attempt += 1
                continue

            raise RuntimeError(
                f"Unexpected error during streaming QA LLM call. "
                f"Error type: {type(e).__name__}. Error: {e}"
            ) from e

        # Stream finished — parse the full accumulated text exactly like
        # _call_qa_llm does (same parser, same repair fallback).
        try:
            result = parser.parse(raw_text)
        except Exception:
            try:
                repaired = repair_json(raw_text)
                result = json.loads(repaired)
            except Exception as repair_err:
                print(
                    f"[qa_chain] Streaming JSON parse+repair both failed — "
                    f"falling back to extracted fragment. Error: {repair_err}"
                )
                result = {
                    "answer": revealed_so_far or raw_text.strip(),
                    "grounded": bool(chunks),
                }

        yield {"type": "final", "result": result, "usage": usage_metadata}
        return

    raise RateLimitExhaustedError(
        kind="rpm", message="RPM retries exhausted during streaming QA LLM call."
    )


# ─────────────────────────────────────────────────────────────────────────────
# ENTRY POINT 1 — list_conversations
# ─────────────────────────────────────────────────────────────────────────────


def list_conversations(student_id: str) -> List[dict]:
    """
    Returns all saved chat records for a student from Supabase.

    No LLM call. No @token_guard.

    Args:
        student_id: Unique student identifier.

    Returns:
        List of dicts with "id" and "name" keys, ordered by created_at.
        Empty list if no conversations exist yet.

    Raises:
        ValueError: If student_id is not a non-empty string.

    Example:
        >>> list_conversations("student_42")
        [
            {"id": "uuid-1", "name": "Sorting Algorithms — Session 1"},
            {"id": "uuid-2", "name": "Trees Introduction"},
        ]
    """
    if not student_id or not isinstance(student_id, str):
        raise ValueError(
            f"'student_id' must be a non-empty string. Got: {repr(student_id)}"
        )

    try:
        result = (
            supabase.table("chats")
            .select("id, name")
            .eq("user_id", student_id)
            .order("created_at")
            .execute()
        )

        conversations = result.data or []
        print(
            f"[qa_chain] Found {len(conversations)} conversation(s) "
            f"for student '{student_id}'."
        )
        return conversations

    except Exception as e:
        raise RuntimeError(
            f"Failed to list conversations for student '{student_id}'. Error: {e}"
        ) from e


# ─────────────────────────────────────────────────────────────────────────────
# ENTRY POINT 2 — run_qa_chain  (@token_guard)
# ─────────────────────────────────────────────────────────────────────────────


@token_guard
def run_qa_chain(
    student_id: str,
    chat_id: str,
    from_condensed_notes: bool,
    store: SupabaseStore,
    llm: BaseChatModel,
    learning_pace: str,
    current_topic: str,
    course: str = None,
) -> Any:
    """
    Main QA entry point. Handles the full STM + LTM + retrieval + generation pipeline.

    STM provides within-session context compression. Summary and turn count are
    read from and written back to chats.stm_summary / chats.stm_turn_count.

    LTM provides cross-session semantic memory. Memories are read from and
    written to the ltm_memories table (per-response, LangMem decides relevance).

    The student's question is read from the last human message in chats.messages.
    The router is responsible for appending the human message to chats.messages
    BEFORE calling this chain. This chain appends the assistant message AFTER
    generating the answer.

    Args:
        student_id:           Unique student identifier.
        chat_id:              UUID of the chats row for this conversation.
        from_condensed_notes: If True, retrieves from the condensed notes collection.
                              If False, retrieves from the original ingested PDF collection.
        store:                SupabaseStore instance.
        llm:                  Language model instance.
        learning_pace:        "slow" | "average" | "fast" — controls explanation depth.
        current_topic:        Topic label injected into the QA prompt.
        course:               Course name for retrieval scoping.

    Returns:
        _SyntheticResponse:
            content = {
                "answer":       str,    # LLM response to the student
                "source_pages": list,   # page numbers from retrieved chunks
                "chat_id":      str,    # UUID of the chat record
                "grounded":     bool,   # True if answer sourced from chunks
                "ltm_usage":    dict,   # LangMem's token usage (router deducts this)
            }
            usage_metadata = accumulated token counts (QA + STM + reformulation)

    Raises:
        ValueError:              On invalid inputs or missing human message.
        RateLimitExhaustedError: If rate limit cannot be recovered from.
        RuntimeError:            On unexpected LLM, parsing, or Supabase failures.
    """

    # ── Input validation ──────────────────────────────────────────────────────

    if not student_id or not isinstance(student_id, str):
        raise ValueError(
            f"'student_id' must be a non-empty string. Got: {repr(student_id)}"
        )

    if not chat_id or not isinstance(chat_id, str):
        raise ValueError(
            f"'chat_id' must be a non-empty string UUID. Got: {repr(chat_id)}"
        )

    valid_paces = {"slow", "average", "fast"}
    if learning_pace not in valid_paces:
        raise ValueError(
            f"'learning_pace' must be one of {valid_paces}. Got: {repr(learning_pace)}"
        )

    print(
        f"[qa_chain] Starting QA — student: '{student_id}' | "
        f"topic: '{current_topic}' | chat: '{chat_id}' | pace: '{learning_pace}'"
    )

    accumulated_usage: dict = {}

    # ── Step 1 — Load chat record (messages + STM) ───────────────────────────

    chat_data = _load_chat(student_id, chat_id)
    messages = chat_data["messages"]
    stm_summary = chat_data["stm_summary"]
    stm_turn_count = chat_data["stm_turn_count"]

    # ── Step 2 — Extract question from last human message ─────────────────────

    question = _extract_last_human_message(messages)
    if not question:
        raise ValueError(
            f"No human message found in chat '{chat_id}'. "
            f"The router must append the student's message to chats.messages "
            f"before calling run_qa_chain()."
        )

    print(f"[qa_chain] Question extracted: '{question[:80]}...'")

    if stm_summary:
        print(f"[qa_chain] STM context loaded ({len(stm_summary)} chars).")
    else:
        print(f"[qa_chain] No prior summary — first turn in this conversation.")

    # ── Step 3+4 — Query LTM and reformulate the question, concurrently ───────
    # [PHASE 2: previously sequential. See _run_ltm_and_reformulation_parallel
    # — both calls still run in full, every turn, nothing is skipped.]

    with _timed_step("LTM + reformulation (parallel)"):
        ltm_context, reformulated_question, reform_usage = (
            _run_ltm_and_reformulation_parallel(
                student_id=student_id,
                question=question,
                stm_summary=stm_summary,
                llm=llm,
            )
        )
    accumulated_usage = _accumulate_tokens(accumulated_usage, reform_usage)

    # ── Step 5 — Retrieve semantic chunks ─────────────────────────────────────

    with _timed_step("retrieval (get_semantic_chunks)"):
        try:
            chunks = get_semantic_chunks(
                store=store,
                query=reformulated_question,
                course=course,
                score_threshold=0.4,
                topic=current_topic,
                condensed=from_condensed_notes,
            )
            print(f"[qa_chain] Retrieved {len(chunks)} chunk(s).")
        except Exception as e:
            print(
                f"[qa_chain] Retrieval failed (non-fatal, proceeding with empty context). Error: {e}"
            )
            chunks = []

    source_pages = _extract_source_pages(chunks)

    # ── Step 6 — Call QA LLM ──────────────────────────────────────────────────

    if USE_GEMINI:
        time.sleep(_REQUEST_DELAY_SECONDS)

    with _timed_step("QA LLM call"):
        result, qa_usage = _call_qa_llm(
            llm=llm,
            question=reformulated_question,
            stm_summary=stm_summary,
            ltm_context=ltm_context,
            chunks=chunks,
            learning_pace=learning_pace,
            current_topic=current_topic,
        )
    accumulated_usage = _accumulate_tokens(accumulated_usage, qa_usage)

    answer = result.get("answer", "").strip()
    grounded = bool(result.get("grounded", False))
    # ── Step 7 — Update STM summary + append assistant message + save ─────────

    with _timed_step("STM update + save chat"):
        updated_summary = _update_stm_summary(stm_summary, question, answer, llm)

        # Append the assistant's message to the messages array
        messages.append({"role": "assistant", "content": answer})

        _save_chat(
            chat_id=chat_id,
            messages=messages,
            updated_summary=updated_summary,
            updated_turn_count=stm_turn_count + 1,
        )

    # ── Step 8 — Update LTM (per-response, LangMem decides relevance) ─────────

    with _timed_step("LTM update (post-answer, non-blocking to user)"):
        ltm_usage = _update_ltm(llm, question, answer, student_id)

    # ── Step 9 — Return ───────────────────────────────────────────────────────

    print(f"[qa_chain] QA chain complete for student '{student_id}'.")

    return _SyntheticResponse(
        content={
            "answer": answer,
            "source_pages": source_pages,
            "chat_id": chat_id,
            "grounded": grounded,
            "ltm_usage": ltm_usage,  # router deducts this separately from token budget
        },
        usage_metadata=accumulated_usage,
    )


# ─────────────────────────────────────────────────────────────────────────────
# PHASE 1 ADDITION — streaming counterpart to run_qa_chain
# ─────────────────────────────────────────────────────────────────────────────


def stream_qa_chain(
    student_id: str,
    chat_id: str,
    from_condensed_notes: bool,
    store: SupabaseStore,
    llm: BaseChatModel,
    learning_pace: str,
    current_topic: str,
    course: str = None,
) -> Iterator[dict]:
    """
    Streaming counterpart to run_qa_chain. Identical pipeline — same
    validation, _load_chat, question extraction, _query_ltm,
    _reformulate_question, and get_semantic_chunks call (k-selection and
    section-expansion are NOT touched here), same _update_stm_summary /
    _save_chat / _update_ltm at the end. The only difference: the QA LLM
    call streams text via _call_qa_llm_stream instead of blocking, and
    this function is a generator.

    NOT wrapped with @token_guard — that decorator expects one finished
    return value with .usage_metadata attached, which doesn't fit a
    generator. Instead this replicates token_guard's two steps by hand,
    using the exact same two helpers it calls internally:
        - get_tokens_remaining(student_id) before starting
        - deduct_tokens(...) after the full answer is assembled

    Yields:
        {"type": "delta", "text": str}      0+ times
        {"type": "done", "content": {...}}  once, on success — same shape
            as run_qa_chain's _SyntheticResponse.content
        {"type": "error", "message": str}   instead of "done", on failure.
            Caller is responsible for rolling back the human message it
            appended before calling this (same as the router already does
            around run_qa_chain today).
    """
    if not student_id or not isinstance(student_id, str):
        raise ValueError(
            f"'student_id' must be a non-empty string. Got: {repr(student_id)}"
        )
    if not chat_id or not isinstance(chat_id, str):
        raise ValueError(
            f"'chat_id' must be a non-empty string UUID. Got: {repr(chat_id)}"
        )
    valid_paces = {"slow", "average", "fast"}
    if learning_pace not in valid_paces:
        raise ValueError(
            f"'learning_pace' must be one of {valid_paces}. Got: {repr(learning_pace)}"
        )

    if get_tokens_remaining(student_id) <= 0:
        yield {"type": "error", "message": "Token balance exhausted."}
        return

    accumulated_usage: dict = {}

    chat_data = _load_chat(student_id, chat_id)
    messages = chat_data["messages"]
    stm_summary = chat_data["stm_summary"]
    stm_turn_count = chat_data["stm_turn_count"]

    question = _extract_last_human_message(messages)
    if not question:
        raise ValueError(
            f"No human message found in chat '{chat_id}'. "
            f"The router must append the student's message to chats.messages "
            f"before calling stream_qa_chain()."
        )

    # [PHASE 2: previously sequential. See _run_ltm_and_reformulation_parallel
    # — both calls still run in full, every turn, nothing is skipped.]
    with _timed_step("LTM + reformulation (parallel)"):
        ltm_context, reformulated_question, reform_usage = (
            _run_ltm_and_reformulation_parallel(
                student_id=student_id,
                question=question,
                stm_summary=stm_summary,
                llm=llm,
            )
        )
    accumulated_usage = _accumulate_tokens(accumulated_usage, reform_usage)

    with _timed_step("retrieval (get_semantic_chunks)"):
        try:
            chunks = get_semantic_chunks(
                store=store,
                query=reformulated_question,
                course=course,
                score_threshold=0.4,
                topic=current_topic,
                condensed=from_condensed_notes,
            )
        except Exception as e:
            print(
                f"[qa_chain] Retrieval failed (non-fatal, proceeding with empty context). Error: {e}"
            )
            chunks = []

    source_pages = _extract_source_pages(chunks)

    if USE_GEMINI:
        time.sleep(_REQUEST_DELAY_SECONDS)

    result = None
    qa_usage: dict = {}
    _qa_llm_start = time.perf_counter()
    try:
        for event in _call_qa_llm_stream(
            llm=llm,
            question=reformulated_question,
            stm_summary=stm_summary,
            ltm_context=ltm_context,
            chunks=chunks,
            learning_pace=learning_pace,
            current_topic=current_topic,
        ):
            if event["type"] == "delta":
                yield {"type": "delta", "text": event["text"]}
            else:  # "final"
                result = event["result"]
                qa_usage = event["usage"]
                print(
                    f"[timing] QA LLM call (full generation): {time.perf_counter() - _qa_llm_start:.2f}s"
                )
    except Exception as exc:
        print(
            f"[qa_chain] stream_qa_chain failed mid-generation — chat {chat_id}: {exc}"
        )
        yield {"type": "error", "message": str(exc)}
        return

        accumulated_usage = _accumulate_tokens(accumulated_usage, qa_usage)

    answer = (result or {}).get("answer", "").strip()
    grounded = bool((result or {}).get("grounded", False))

    # [PHASE 2] Tell the client we're done as soon as the answer itself is
    # ready — the student doesn't need to wait on STM/LTM housekeeping or
    # token deduction to get their input box back. Everything below this
    # yield still runs, in full, on this same request — it just runs
    # after the user-visible part is already delivered, not before.
    yield {
        "type": "done",
        "content": {
            "answer": answer,
            "source_pages": source_pages,
            "chat_id": chat_id,
            "grounded": grounded,
        },
    }

    def _post_done_stm_save():
        try:
            with _timed_step("STM update + save chat (post-done, background)"):
                updated_summary = _update_stm_summary(stm_summary, question, answer, llm)
                messages.append({"role": "assistant", "content": answer})
                _save_chat(
                    chat_id=chat_id,
                    messages=messages,
                    updated_summary=updated_summary,
                    updated_turn_count=stm_turn_count + 1,
                )
        except Exception as e:
            # Non-fatal by necessity: the client has already been told
            # "done" and can't be un-told. Logged loudly so it's not silent.
            print(f"[qa_chain] POST-DONE STM save failed for chat {chat_id}: {e}")

    def _post_done_ltm_update():
        try:
            with _timed_step("LTM update (post-done, background)"):
                _update_ltm(llm, question, answer, student_id)
        except Exception as e:
            print(f"[qa_chain] POST-DONE LTM update failed for chat {chat_id}: {e}")

    def _post_done_token_deduction():
        try:
            # NOTE: if a provider ever doesn't attach usage_metadata to
            # streaming chunks, this deducts 0 rather than crashing —
            # failing token accounting after the answer was already shown
            # is worse UX than under-deducting for one turn.
            deduct_tokens(
                student_id=student_id,
                input_tokens=accumulated_usage.get("input_tokens", 0),
                output_tokens=accumulated_usage.get("output_tokens", 0),
                total_tokens=accumulated_usage.get("total_tokens", 0),
                chain_name="stream_qa_chain",
            )
        except Exception as e:
            print(f"[qa_chain] POST-DONE token deduction failed for chat {chat_id}: {e}")

    # [PHASE 2] These three don't depend on each other's output — running
    # them concurrently means they take roughly as long as the slowest
    # one, not the sum of all three. Each still catches its own errors
    # independently, exactly as it did running sequentially, so one
    # failing has no effect on the others.
    with _timed_step("STM+LTM+tokens (post-done, parallel)"):
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = [
                executor.submit(_post_done_stm_save),
                executor.submit(_post_done_ltm_update),
                executor.submit(_post_done_token_deduction),
            ]
            for f in futures:
                f.result()  # each function already swallows its own exceptions


# ─────────────────────────────────────────────────────────────────────────────
# ENTRY POINT 3 — view_ltm
# ─────────────────────────────────────────────────────────────────────────────


def view_ltm(student_id: str) -> str:
    """
    Returns all stored long-term memories for a student as a human-readable string.

    Reads directly from ltm_memories table. No LLM call. No @token_guard.

    Args:
        student_id: Unique student identifier.

    Returns:
        Indexed string of all stored memories, one per line.
        Returns a 'no memories' message if the table has no rows for this student.

    Raises:
        ValueError:   If student_id is not a non-empty string.
        RuntimeError: If the Supabase query fails.

    Example:
        >>> print(view_ltm("student_42"))
        Long-Term Memories:
        ────────────────────────────────────────
        1. Student confused O(n) with O(n²) when describing bubble sort.
        2. Student understands merge sort's divide-and-conquer structure well.
    """
    if not student_id or not isinstance(student_id, str):
        raise ValueError(
            f"'student_id' must be a non-empty string. Got: {repr(student_id)}"
        )

    try:
        result = (
            supabase.table("ltm_memories")
            .select("value")
            .eq("user_id", student_id)
            .order("created_at")
            .execute()
        )

        memories = [row["value"] for row in (result.data or []) if row.get("value")]

        if not memories:
            return "No long-term memories stored yet for student."

        lines = ["Long-Term Memories:", "─" * 40]
        for i, mem in enumerate(memories):
            lines.append(f"{i + 1}. {mem}")

        return "\n".join(lines)

    except Exception as e:
        raise RuntimeError(
            f"Failed to load LTM for student '{student_id}'. Error: {e}"
        ) from e
