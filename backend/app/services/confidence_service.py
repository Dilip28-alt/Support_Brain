"""
Confidence scoring service (Bonus Feature — Step 14).

Computes a deterministic, grounded estimated confidence indicator from 0 to 100
for AI-generated chat answers and Gmail-generated email reply drafts.
Never asks the LLM to invent a confidence percentage.
"""
import re
from typing import List, Optional, Dict, Any, Set

FALLBACK_PHRASES = (
    "thank you! the team will reply to you soon.",
    "thank you for reaching out. our team will review your inquiry and respond shortly.",
)

NEGATIVE_SIGNALS = (
    "do not provide",
    "does not provide",
    "do not offer",
    "does not offer",
    "do not have information",
    "no information",
    "not mentioned in",
    "outside our documentation",
    "review your inquiry",
    "review your request",
    "cannot answer",
    "unable to provide",
    "team will review",
    "team will respond",
    "i don't have enough information",
    "not specified in our",
)

STOP_WORDS = {
    "does", "what", "have", "provide", "provides", "about", "your", "with",
    "from", "that", "this", "help", "please", "thanks", "thank", "will",
    "would", "could", "should", "there", "their", "they", "them", "when",
    "where", "which", "while", "been", "being", "were", "into", "over",
    "also", "just", "very", "more", "most", "some", "such", "only", "then",
    "than", "here", "hello", "dear", "best", "regards", "team", "support",
    "reaching", "contacting", "inquiry", "question", "based", "documentation",
}


def _extract_substantive_tokens(text: str) -> Set[str]:
    if not text:
        return set()
    tokens = set(re.findall(r"\b[a-zA-Z0-9]{4,}\b", text.lower()))
    return tokens - STOP_WORDS


def normalize_confidence_pct(value: Optional[float]) -> Optional[int]:
    """Normalize either a 0.0-1.0 float or a 0-100 score to an int in [0, 100]."""
    if value is None:
        return None
    val = float(value)
    if 0.0 < val <= 1.0:
        val = val * 100.0
    return max(0, min(100, int(round(val))))


def compute_grounded_confidence(
    question: str,
    answer: str,
    knowledge_results: Optional[List[Dict[str, Any]]] = None,
    lesson_similarity: Optional[float] = None,
    top_similarity_override: Optional[float] = None,
    chunks_override: Optional[List[str]] = None,
) -> int:
    """
    Compute an estimated confidence indicator (0-100 integer) based on:
      1. Presence of a verified owner Lesson match (highest grounding).
      2. Semantic retrieval similarity of top retrieved chunks.
      3. Multi-chunk corroboration / retrieval quality.
      4. Question-to-context topical grounding (substantive keyword overlap).
      5. Answer-to-context grounding (ensuring answer terms appear in context).
      6. Refusal / fallback detection (forces 0 when AI cannot answer).

    Note: This is an estimated confidence indicator, not a statistically
    calibrated probability.
    """
    if not answer or not answer.strip():
        return 0

    ans_stripped = answer.strip().lower()

    # 1. Exact fallback or explicit refusal / negative signal -> 0
    if any(ans_stripped == fb for fb in FALLBACK_PHRASES):
        return 0
    if any(sig in ans_stripped for sig in NEGATIVE_SIGNALS):
        return 0

    # 2. Verified owner lesson takes priority with high grounded confidence
    if lesson_similarity is not None:
        sim = max(0.0, min(1.0, float(lesson_similarity)))
        if sim >= 0.99:
            return 98
        # Scale 0.70..0.99 -> 86..97
        score = int(round(85 + sim * 13))
        return max(85, min(98, score))

    # Build chunk texts and similarities
    similarities: List[float] = []
    chunk_texts: List[str] = []

    if knowledge_results:
        for r in knowledge_results:
            if isinstance(r, dict):
                if "similarity" in r and r["similarity"] is not None:
                    similarities.append(max(0.0, min(1.0, float(r["similarity"]))))
                if r.get("content"):
                    chunk_texts.append(str(r["content"]))
    else:
        if top_similarity_override is not None:
            similarities.append(max(0.0, min(1.0, float(top_similarity_override))))
        if chunks_override:
            chunk_texts = [str(c) for c in chunks_override if c]

    # 3. No supporting knowledge retrieved -> low/zero confidence
    if not similarities and not chunk_texts:
        return 0

    top_sim = similarities[0] if similarities else 0.0
    if top_sim <= 0.0:
        return 0

    top_3 = similarities[:3]
    avg_top3 = sum(top_3) / len(top_3)

    # 4. Question-to-context topical grounding
    q_tokens = _extract_substantive_tokens(question)
    ctx_tokens = _extract_substantive_tokens(" ".join(chunk_texts)) if chunk_texts else set()

    if q_tokens and ctx_tokens:
        q_overlap_ratio = len(q_tokens & ctx_tokens) / len(q_tokens)
    elif not chunk_texts:
        # Fallback when chunks text wasn't passed (legacy caller)
        q_overlap_ratio = top_sim
    else:
        q_overlap_ratio = 0.5

    # Completely ungrounded query topic with weak/moderate similarity -> keep low
    if q_tokens and ctx_tokens and len(q_tokens & ctx_tokens) == 0 and top_sim < 0.78:
        return min(25, int(round(top_sim * 30)))

    # 5. Answer-to-context grounding
    a_tokens = _extract_substantive_tokens(answer)
    if a_tokens and ctx_tokens:
        a_overlap_ratio = len(a_tokens & ctx_tokens) / len(a_tokens)
    elif not chunk_texts:
        a_overlap_ratio = top_sim
    else:
        a_overlap_ratio = 0.5

    # 6. Combine signals into 0-100 score
    # Primary retrieval strength (0..68) + question grounding (0..18) + answer grounding (0..14)
    retrieval_component = (top_sim * 56.0) + (avg_top3 * 12.0)
    question_component = min(1.0, q_overlap_ratio * 1.25) * 18.0
    answer_component = min(1.0, a_overlap_ratio * 1.4) * 14.0

    raw_score = retrieval_component + question_component + answer_component

    # Penalize low similarity retrievals so weak context never scores falsely high
    if top_sim < 0.50:
        raw_score *= (top_sim / 0.50) * 0.75

    return max(0, min(100, int(round(raw_score))))
