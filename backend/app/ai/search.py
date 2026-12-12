"""
Semantic search — retrieve relevant knowledge chunks and lessons using pgvector,
with automatic PostgreSQL lexical relevance fallback when external embedding API
is unavailable or geo-restricted.
All searches are strictly filtered by business_id.
"""
import re
from typing import List, Optional, Set
from uuid import UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text
from app.ai.gemini_client import get_embedding
from app.config import get_settings
import logging

logger = logging.getLogger(__name__)
settings = get_settings()

LEXICAL_STOP_WORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "do", "does", "did", "can", "could", "will", "would", "should", "may",
    "might", "have", "has", "had", "i", "me", "my", "we", "our", "you",
    "your", "it", "its", "this", "that", "these", "those", "of", "in",
    "on", "at", "to", "for", "with", "about", "from", "by", "as", "or",
    "and", "but", "if", "so", "please", "hi", "hello", "hey", "thanks",
    "thank", "what", "how", "when", "where", "which", "who", "why", "tell",
    "know", "want", "need", "get", "give",
}


def _extract_keywords(text_val: str) -> Set[str]:
    if not text_val:
        return set()
    raw = re.findall(r"\b[a-z0-9]{2,}\b", text_val.lower())
    filtered = {w for w in raw if w not in LEXICAL_STOP_WORDS and len(w) >= 3}
    return filtered if filtered else {w for w in raw if w not in LEXICAL_STOP_WORDS}


def _lexical_similarity(query: str, target: str) -> float:
    """
    Compute a conservative 0.0-0.95 lexical relevance score between a query
    and a candidate chunk/lesson strictly from real word & prefix matches.
    Returns 0.0 when no substantive query keyword matches.
    """
    q_clean = re.sub(r"\s+", " ", (query or "").strip().lower())
    t_clean = re.sub(r"\s+", " ", (target or "").strip().lower())
    if not q_clean or not t_clean:
        return 0.0
    if q_clean == t_clean:
        return 1.0
    if len(q_clean) >= 6 and q_clean in t_clean:
        return 0.90

    q_words = _extract_keywords(q_clean)
    if not q_words:
        return 0.0
    t_words = set(re.findall(r"\b[a-z0-9]{2,}\b", t_clean))

    matched = 0.0
    for qw in q_words:
        if qw in t_words:
            matched += 1.0
        elif len(qw) >= 4:
            # Handle simple singular/plural (e.g. "laptops" <-> "laptop")
            stem = qw.rstrip("s")
            if stem in t_words or any(tw.startswith(stem) and abs(len(tw) - len(stem)) <= 2 for tw in t_words):
                matched += 0.9

    if matched <= 0:
        return 0.0

    ratio = matched / len(q_words)
    # Require meaningful coverage so off-topic questions stay below threshold
    if len(q_words) >= 3 and matched < 1.5 and ratio < 0.5:
        return round(ratio * 0.45, 4)

    # Scale strong keyword matches into 0.58-0.88 range
    score = 0.50 + (ratio * 0.38)
    return round(min(0.88, score), 4)


_EMBEDDING_UNSET = object()


async def search_knowledge(
    db: AsyncSession,
    business_id: UUID,
    query: str,
    top_k: int = None,
    threshold: float = None,
    query_embedding=_EMBEDDING_UNSET,
) -> List[dict]:
    """
    Semantic search over knowledge_chunks for a specific business.
    Falls back to PostgreSQL lexical search over the business's real knowledge_chunks
    if Gemini embedding API is unavailable or geo-restricted.
    """
    top_k = top_k or settings.TOP_K_CHUNKS
    threshold = threshold or settings.SIMILARITY_THRESHOLD

    if query_embedding is _EMBEDDING_UNSET:
        query_embedding = get_embedding(query, task_type="RETRIEVAL_QUERY")

    if query_embedding is not None:
        embedding_str = "[" + ",".join(str(x) for x in query_embedding) + "]"
        sql = text("""
            SELECT
                kc.id,
                kc.source_id,
                kc.content,
                ks.title AS source_title,
                ks.source_type AS source_type,
                ks.file_name AS file_name,
                ks.source_url AS source_url,
                1 - (kc.embedding <=> :embedding ::vector) AS similarity
            FROM knowledge_chunks kc
            JOIN knowledge_sources ks ON kc.source_id = ks.id
            WHERE kc.business_id = :business_id
              AND kc.embedding IS NOT NULL
              AND 1 - (kc.embedding <=> :embedding ::vector) >= :threshold
            ORDER BY kc.embedding <=> :embedding ::vector
            LIMIT :top_k
        """)

        result = await db.execute(sql, {
            "embedding": embedding_str,
            "business_id": str(business_id),
            "threshold": threshold,
            "top_k": top_k,
        })
        rows = result.fetchall()

        return [
            {
                "chunk_id": row.id,
                "source_id": row.source_id,
                "content": row.content,
                "source_title": row.source_title,
                "source_type": str(row.source_type) if row.source_type is not None else None,
                "file_name": row.file_name,
                "source_url": row.source_url,
                "similarity": float(row.similarity),
            }
            for row in rows
        ]

    # Lexical fallback over this business's real knowledge_chunks (when embedding API failed)
    lex_sql = text("""
        SELECT
            kc.id,
            kc.source_id,
            kc.content,
            ks.title AS source_title,
            ks.source_type AS source_type,
            ks.file_name AS file_name,
            ks.source_url AS source_url
        FROM knowledge_chunks kc
        JOIN knowledge_sources ks ON kc.source_id = ks.id
        WHERE kc.business_id = :business_id
    """)
    lex_res = await db.execute(lex_sql, {"business_id": str(business_id)})
    scored = []
    for row in lex_res.fetchall():
        sim = _lexical_similarity(query, f"{row.source_title or ''} {row.content or ''}")
        if sim >= threshold:
            scored.append({
                "chunk_id": row.id,
                "source_id": row.source_id,
                "content": row.content,
                "source_title": row.source_title,
                "source_type": str(row.source_type) if row.source_type is not None else None,
                "file_name": row.file_name,
                "source_url": row.source_url,
                "similarity": sim,
            })

    scored.sort(key=lambda x: x["similarity"], reverse=True)
    return scored[:top_k]


async def search_lessons(
    db: AsyncSession,
    business_id: UUID,
    query: str,
    top_k: int = 3,
    threshold: float = 0.70,   # lessons confidence cutoff (calibrated for gemini-embedding-001)
    query_embedding=_EMBEDDING_UNSET,
) -> List[dict]:
    """
    Semantic search over active lessons for a specific business.
    Lessons are always checked before knowledge chunks.
    Falls back cleanly to exact-phrase + lexical matching if Gemini embeddings are unavailable.
    """
    query_clean = query.strip()
    if query_embedding is _EMBEDDING_UNSET:
        query_embedding = get_embedding(query_clean, task_type="RETRIEVAL_QUERY")

    if query_embedding is not None:
        embedding_str = "[" + ",".join(str(x) for x in query_embedding) + "]"
        sql = text("""
            SELECT
                l.id,
                l.question,
                l.corrected_answer,
                l.original_answer,
                l.owner_comment,
                CASE
                    WHEN LOWER(TRIM(l.question)) = LOWER(TRIM(:query_exact)) THEN 1.0
                    WHEN l.embedding IS NOT NULL THEN (1 - (l.embedding <=> :embedding ::vector))
                    ELSE 0.0
                END AS similarity
            FROM lessons l
            WHERE l.business_id = :business_id
              AND l.is_active = true
              AND (
                LOWER(TRIM(l.question)) = LOWER(TRIM(:query_exact))
                OR (l.embedding IS NOT NULL AND 1 - (l.embedding <=> :embedding ::vector) >= :threshold)
              )
            ORDER BY similarity DESC
            LIMIT :top_k
        """)

        result = await db.execute(sql, {
            "embedding": embedding_str,
            "business_id": str(business_id),
            "query_exact": query_clean,
            "threshold": threshold,
            "top_k": top_k,
        })
        rows = result.fetchall()
        return [
            {
                "lesson_id": row.id,
                "id": row.id,
                "question": row.question,
                "corrected_answer": row.corrected_answer,
                "original_answer": row.original_answer,
                "similarity": float(row.similarity),
            }
            for row in rows
        ]

    # Lexical fallback over active lessons for this business
    lex_sql = text("""
        SELECT
            l.id,
            l.question,
            l.corrected_answer,
            l.original_answer
        FROM lessons l
        WHERE l.business_id = :business_id
          AND l.is_active = true
    """)
    res = await db.execute(lex_sql, {"business_id": str(business_id)})
    scored = []
    for row in res.fetchall():
        sim = _lexical_similarity(query_clean, row.question or "")
        if sim >= threshold:
            scored.append({
                "lesson_id": row.id,
                "id": row.id,
                "question": row.question,
                "corrected_answer": row.corrected_answer,
                "original_answer": row.original_answer,
                "similarity": sim,
            })

    scored.sort(key=lambda x: x["similarity"], reverse=True)
    return scored[:top_k]
