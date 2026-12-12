"""
Knowledge Gaps Service (Bonus Feature — Step 16).

Identifies top 5 unanswered customer questions that went to Pending because the
Knowledge Brain could not adequately answer them over the last 7 days (IST),
groups repeated / semantically similar questions without merging unrelated topics,
and handles the "Add answer to Brain" workflow (with embeddings & deduplication).
"""
import re
from difflib import SequenceMatcher
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import List, Optional, Dict, Any, Set
from uuid import UUID
import logging

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.models.models import (
    PendingQuestion, PendingQuestionStatus, Lesson, KnowledgeSource
)
from app.services.knowledge_service import ingest_text
from app.ai.gemini_client import get_embedding
from app.utils.html_utils import clean_html_to_text, is_html_content

logger = logging.getLogger(__name__)
try:
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    IST = timezone(timedelta(hours=5, minutes=30))

GAP_STOP_WORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "do", "does", "did", "can", "could", "will", "would", "should", "may",
    "might", "have", "has", "had", "i", "me", "my", "we", "our", "you",
    "your", "it", "its", "this", "that", "these", "those", "of", "in",
    "on", "at", "to", "for", "with", "about", "from", "by", "as", "or",
    "and", "but", "if", "so", "please", "hi", "hello", "hey", "thanks",
    "thank", "what", "how", "when", "where", "which", "who", "why", "tell",
    "know", "want", "need", "get", "give", "company", "business",
}


def normalize_question_text(text: str) -> str:
    """Clean and normalize a question string for deduplication and grouping."""
    if not text:
        return ""
    cleaned = clean_html_to_text(text) if is_html_content(text) else text
    cleaned = re.sub(r"\s+", " ", cleaned.strip())
    return cleaned


def _canonical_key(text: str) -> str:
    lowered = text.lower()
    lowered = re.sub(r"[^\w\s]", " ", lowered)
    return re.sub(r"\s+", " ", lowered).strip()


def _content_tokens(text: str) -> Set[str]:
    words = set(re.findall(r"\b[a-z0-9]{2,}\b", _canonical_key(text)))
    filtered = words - GAP_STOP_WORDS
    return filtered if filtered else words


def are_questions_similar(q1: str, q2: str) -> bool:
    """
    Determine whether two unanswered questions represent the same knowledge gap.
    Conservative enough to avoid merging unrelated questions, while grouping
    casing/punctuation variations and close paraphrases.
    """
    c1 = _canonical_key(q1)
    c2 = _canonical_key(q2)
    if not c1 or not c2:
        return False
    if c1 == c2:
        return True

    # High character sequence similarity (e.g. minor typo or punctuation/wording tweak)
    seq_ratio = SequenceMatcher(None, c1, c2).ratio()
    if seq_ratio >= 0.84:
        return True

    # Substantive token Jaccard similarity (e.g. "What is your return policy?" vs "return policy details?")
    t1 = _content_tokens(c1)
    t2 = _content_tokens(c2)
    if not t1 or not t2:
        return False
    inter = len(t1 & t2)
    union = len(t1 | t2)
    jaccard = inter / union if union > 0 else 0.0

    # Require strong token overlap (at least 2 shared substantive words or >= 0.70 Jaccard)
    if jaccard >= 0.70 and inter >= 1:
        return True
    if inter >= 2 and jaccard >= 0.60 and seq_ratio >= 0.55:
        return True

    return False


async def get_knowledge_gaps(
    db: AsyncSession,
    business_id: UUID,
    days: int = 7,
    limit: int = 5,
    start_utc: Optional[datetime] = None,
    end_utc: Optional[datetime] = None,
    include_resolved: bool = False,
) -> List[Dict[str, Any]]:
    """
    Compute top `limit` knowledge gaps for `business_id` over the last `days` in IST
    (or an explicit UTC window when called by Daily Summary).
    Only includes questions routed to Pending due to insufficient knowledge
    (excludes sensitive-word safety blocks).
    """
    if start_utc is None:
        now_ist = datetime.now(IST)
        start_ist = now_ist - timedelta(days=days)
        start_utc = start_ist.astimezone(timezone.utc)

    query = select(PendingQuestion).where(
        PendingQuestion.business_id == business_id,
        PendingQuestion.created_at >= start_utc,
    )
    if end_utc is not None:
        query = query.where(PendingQuestion.created_at < end_utc)
    if not include_resolved:
        query = query.where(PendingQuestion.status == PendingQuestionStatus.open)

    query = query.order_by(PendingQuestion.created_at.desc())
    result = await db.execute(query)
    rows = result.scalars().all()

    # Deduplicate duplicate processing events:
    # - same email_message_id counted once
    # - same (conversation_id, canonical_question) within 60s counted once
    seen_email_ids: Set[UUID] = set()
    seen_conv_events: List[tuple] = []
    valid_rows: List[PendingQuestion] = []

    for pq in rows:
        # Exclude emails routed due to sensitive-word safety rules or AI outages (not knowledge gaps)
        if pq.routing_reason in ("sensitive_word", "ai_timeout", "ai_failure"):
            continue

        norm_q = normalize_question_text(pq.customer_question)
        if not norm_q:
            continue

        if pq.email_message_id:
            if pq.email_message_id in seen_email_ids:
                continue
            seen_email_ids.add(pq.email_message_id)

        canon = _canonical_key(norm_q)
        if pq.conversation_id and pq.created_at:
            is_dup = False
            for prev_cid, prev_canon, prev_ts in seen_conv_events:
                if prev_cid == pq.conversation_id and prev_canon == canon:
                    if abs((pq.created_at - prev_ts).total_seconds()) <= 60:
                        is_dup = True
                        break
            if is_dup:
                continue
            seen_conv_events.append((pq.conversation_id, canon, pq.created_at))

        valid_rows.append(pq)

    # Group similar questions
    clusters: List[Dict[str, Any]] = []
    for pq in valid_rows:
        norm_q = normalize_question_text(pq.customer_question)
        placed = False
        for cluster in clusters:
            if are_questions_similar(cluster["question"], norm_q):
                cluster["occurrences"] += 1
                cluster["pending_question_ids"].append(str(pq.id))
                src = pq.source.value if hasattr(pq.source, "value") else str(pq.source)
                if src not in cluster["sources"]:
                    cluster["sources"].append(src)
                if pq.created_at and (cluster["latest_asked_at"] is None or pq.created_at > cluster["latest_asked_at"]):
                    cluster["latest_asked_at"] = pq.created_at
                placed = True
                break
        if not placed:
            src = pq.source.value if hasattr(pq.source, "value") else str(pq.source)
            clusters.append({
                "question": norm_q,
                "occurrences": 1,
                "pending_question_ids": [str(pq.id)],
                "sources": [src],
                "latest_asked_at": pq.created_at,
            })

    # Sort by occurrences descending, then latest_asked_at descending
    clusters.sort(
        key=lambda c: (c["occurrences"], c["latest_asked_at"] or datetime.min.replace(tzinfo=timezone.utc)),
        reverse=True,
    )

    return clusters[:limit]


async def add_knowledge_gap_answer(
    db: AsyncSession,
    business_id: UUID,
    question: str,
    answer: str,
    pending_question_ids: Optional[List[UUID]] = None,
) -> Dict[str, Any]:
    """
    Save an owner-provided answer for a Knowledge Gap into:
      1. Knowledge Brain (`knowledge_sources` + `knowledge_chunks` with Gemini embeddings via `ingest_text`)
      2. Verified `Lesson` (with embedding so RAG prioritizes it reliably)
      3. Resolve matching open `PendingQuestion` rows for this business

    Prevents duplicate submissions cleanly.
    """
    clean_q = normalize_question_text(question)
    clean_a = answer.strip()
    if not clean_q or len(clean_q) < 2:
        raise ValueError("Question cannot be empty")
    if not clean_a or len(clean_a) < 2:
        raise ValueError("Answer cannot be empty")

    # 1. Duplicate check on KnowledgeSource title/content for this business
    title = f"Knowledge Gap Q&A: {clean_q[:80]}"
    qa_content = f"Question: {clean_q}\n\nAnswer: {clean_a}"

    existing_src_res = await db.execute(
        select(KnowledgeSource).where(
            KnowledgeSource.business_id == business_id,
            KnowledgeSource.original_content == qa_content,
        )
    )
    existing_source = existing_src_res.scalars().first()
    if existing_source:
        knowledge_source_id = existing_source.id
        already_existed = True
    else:
        source = await ingest_text(
            db=db,
            business_id=business_id,
            title=title,
            content=qa_content,
        )
        knowledge_source_id = source.id
        already_existed = False

    # 2. Upsert active Lesson with embedding (prevents duplicate active lessons for same question)
    existing_lessons_res = await db.execute(
        select(Lesson).where(
            Lesson.business_id == business_id,
            Lesson.is_active == True,
        )
    )
    canon_q = _canonical_key(clean_q)
    matched_lesson = None
    for l in existing_lessons_res.scalars().all():
        if _canonical_key(l.question) == canon_q:
            matched_lesson = l
            break

    lesson_id = None
    if matched_lesson:
        matched_lesson.corrected_answer = clean_a
        matched_lesson.owner_comment = "Updated via Analytics Knowledge Gaps"
        lesson_id = matched_lesson.id
    else:
        try:
            emb = get_embedding(clean_q, task_type="RETRIEVAL_DOCUMENT")
        except Exception as e:
            logger.warning(f"Embedding generation failed for knowledge gap lesson: {e}")
            emb = None
        new_lesson = Lesson(
            business_id=business_id,
            question=clean_q,
            original_answer="Thank you! The team will reply to you soon.",
            corrected_answer=clean_a,
            owner_comment="Added to Brain via Analytics Knowledge Gaps",
            embedding=emb,
            is_active=True,
        )
        db.add(new_lesson)
        await db.flush()
        lesson_id = new_lesson.id

    # 3. Resolve associated open pending questions strictly for this business
    now = datetime.now(timezone.utc)
    resolved_count = 0

    if pending_question_ids:
        pq_res = await db.execute(
            select(PendingQuestion).where(
                PendingQuestion.business_id == business_id,
                PendingQuestion.id.in_(pending_question_ids),
                PendingQuestion.status == PendingQuestionStatus.open,
            )
        )
        for pq in pq_res.scalars().all():
            pq.owner_answer = clean_a
            pq.status = PendingQuestionStatus.resolved
            pq.resolved_at = now
            resolved_count += 1
    else:
        # Resolve any open pending questions matching this question in the same business
        pq_res = await db.execute(
            select(PendingQuestion).where(
                PendingQuestion.business_id == business_id,
                PendingQuestion.status == PendingQuestionStatus.open,
            )
        )
        for pq in pq_res.scalars().all():
            if are_questions_similar(pq.customer_question, clean_q):
                pq.owner_answer = clean_a
                pq.status = PendingQuestionStatus.resolved
                pq.resolved_at = now
                resolved_count += 1

    await db.commit()

    return {
        "status": "already_exists" if already_existed else "created",
        "knowledge_source_id": str(knowledge_source_id),
        "lesson_id": str(lesson_id) if lesson_id else None,
        "resolved_pending_count": resolved_count,
        "message": (
            "Answer was already in your Knowledge Brain."
            if already_existed
            else "Answer saved to Knowledge Brain and indexed with embeddings!"
        ),
    }
