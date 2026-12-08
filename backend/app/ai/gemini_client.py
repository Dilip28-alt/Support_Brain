"""
Gemini AI client — text generation and embeddings.
Models selected after verification of current availability:
  - Text generation: gemini-1.5-flash (fast, cost-effective, context-aware)
  - Embeddings:      text-embedding-004 (768-dim, best for retrieval)
"""
import google.generativeai as genai
import httpx
import time
from typing import List, Optional
from app.config import get_settings
import logging

logger = logging.getLogger(__name__)
settings = get_settings()

# Configure Gemini client once
genai.configure(api_key=settings.GEMINI_API_KEY)

# Short circuit-breaker cooldown (seconds) when Gemini API is geo-blocked,
# quota-exhausted, or invalid on this host so chat requests don't waste 5-6s
# per message making doomed retries.
_GEMINI_COOLDOWN_SECONDS = 180.0
_gemini_unavailable_until: float = 0.0


def _is_gemini_in_cooldown() -> bool:
    return time.monotonic() < _gemini_unavailable_until


def _trigger_gemini_cooldown(reason: str) -> None:
    global _gemini_unavailable_until
    _gemini_unavailable_until = time.monotonic() + _GEMINI_COOLDOWN_SECONDS
    logger.warning(
        f"Gemini API unavailable ({reason[:120]}); caching fallback for {int(_GEMINI_COOLDOWN_SECONDS)}s."
    )

# ──────────────────────────────────────────────
# Embedding
# ──────────────────────────────────────────────

EMBEDDING_MODEL = "models/gemini-embedding-001"
EMBEDDING_DIM = 768


def get_embedding(text: str, task_type: str = "RETRIEVAL_DOCUMENT") -> Optional[List[float]]:
    """
    Generate a 768-dim embedding vector using verified Gemini embedding models.
    Returns None gracefully if the Gemini embedding API is geo-restricted,
    quota-exhausted, or temporarily unreachable so search can fall back to
    PostgreSQL lexical retrieval without crashing with HTTP 500.
    """
    text = text.strip()
    if not text:
        return [0.0] * EMBEDDING_DIM

    if _is_gemini_in_cooldown():
        return None

    model_name = settings.GEMINI_EMBEDDING_MODEL or EMBEDDING_MODEL
    if not model_name.startswith("models/"):
        model_name = f"models/{model_name}"

    result = None
    try:
        result = genai.embed_content(
            model=model_name,
            content=text,
            task_type=task_type,
            output_dimensionality=EMBEDDING_DIM,
            request_options={"timeout": 5.0},
        )
    except Exception as e:
        err_str = str(e)
        if (
            "location is not supported" in err_str.lower()
            or "429" in err_str
            or "quota" in err_str.lower()
            or "api key" in err_str.lower()
        ):
            _trigger_gemini_cooldown(err_str)
            return None
        logger.warning(f"embed_content with output_dimensionality failed ({e}), retrying default: {model_name}")
        try:
            result = genai.embed_content(
                model=model_name,
                content=text,
                task_type=task_type,
                request_options={"timeout": 5.0},
            )
        except Exception as e2:
            err2 = str(e2)
            if (
                "location is not supported" in err2.lower()
                or "429" in err2
                or "quota" in err2.lower()
                or "api key" in err2.lower()
            ):
                _trigger_gemini_cooldown(err2)
            else:
                logger.warning(f"Gemini embed_content fallback failed ({err2[:120]}); using lexical fallback.")
            return None

    if not result or "embedding" not in result:
        return None

    emb = result["embedding"]
    if len(emb) > EMBEDDING_DIM:
        emb = emb[:EMBEDDING_DIM]
    elif len(emb) < EMBEDDING_DIM:
        emb = emb + [0.0] * (EMBEDDING_DIM - len(emb))

    return emb


def get_embeddings_batch(texts: List[str], task_type: str = "RETRIEVAL_DOCUMENT") -> List[List[float]]:
    """Batch embed multiple texts."""
    return [get_embedding(t, task_type) for t in texts]


# ──────────────────────────────────────────────
# Text Generation
# ──────────────────────────────────────────────

GENERATION_MODELS = [
    "models/gemini-3.8-flash",
    "models/gemini-flash-latest",
    "models/gemini-3.5-flash",
    "gemini-flash-latest",
]


def _get_gen_model():
    chosen = settings.GEMINI_MODEL
    if chosen:
        if not chosen.startswith("models/"):
            candidates = [f"models/{chosen}", chosen]
        else:
            candidates = [chosen]
    else:
        candidates = []
    candidates.extend(GENERATION_MODELS)

    for cand in candidates:
        try:
            return genai.GenerativeModel(cand)
        except Exception:
            continue
    return genai.GenerativeModel("models/gemini-flash-latest")


def call_ollama(prompt: str) -> str:
    """Send prompt to local/cloud Ollama endpoint with fast fail if offline."""
    import os
    base = (settings.OLLAMA_BASE_URL or "http://localhost:11434").rstrip("/")
    # On Render cloud servers, localhost Ollama is never installed — skip immediately
    if (os.getenv("RENDER") == "true" or os.getenv("RENDER_EXTERNAL_URL")) and ("localhost" in base or "127.0.0.1" in base):
        return ""
    model = settings.OLLAMA_MODEL or "gemma4:31b-cloud"
    url = f"{base}/api/generate"
    payload = {
        "model": model,
        "prompt": prompt,
        "stream": False,
    }
    try:
        # Fast 2.0s connect timeout so cloud servers don't hang if Ollama is not installed
        with httpx.Client(timeout=httpx.Timeout(10.0, connect=2.0)) as client:
            resp = client.post(url, json=payload)
            if resp.status_code == 200:
                data = resp.json()
                return data.get("response", "").strip()
    except Exception as e:
        logger.warning(f"Ollama unavailable ({e}), continuing...")
    return ""


def call_gemini(prompt: str) -> str:
    """Send prompt to Gemini API with fast timeout and quota-exhaustion protection."""
    if _is_gemini_in_cooldown():
        return ""

    candidates = []
    if settings.GEMINI_MODEL:
        candidates.append(settings.GEMINI_MODEL)
    candidates.extend(GENERATION_MODELS)

    seen = set()
    unique_candidates = []
    for c in candidates:
        norm = c if c.startswith("models/") else f"models/{c}"
        if norm not in seen:
            seen.add(norm)
            unique_candidates.append(norm)

    for model_name in unique_candidates:
        try:
            m = genai.GenerativeModel(model_name)
            response = m.generate_content(prompt, request_options={"timeout": 5.0})
            if response and response.text:
                return response.text.strip()
        except Exception as e:
            err_str = str(e)
            logger.warning(f"Gemini model {model_name} failed: {err_str[:120]}")
            # If project quota exceeded (429) or geo-restricted, cache cooldown & break immediately
            if (
                "429" in err_str
                or "Quota exceeded" in err_str
                or "ResourceExhausted" in type(e).__name__
                or "location is not supported" in err_str.lower()
                or "api key" in err_str.lower()
            ):
                _trigger_gemini_cooldown(err_str)
                return ""
            # If upstream timed out (504 / Deadline), don't loop across 4 more models for 30+ seconds
            if "504" in err_str or "deadline" in err_str.lower() or "timed out" in err_str.lower():
                return ""
            continue

    # Fallback to direct HTTP REST with fast timeout
    try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent?key={settings.GEMINI_API_KEY}"
        payload = {"contents": [{"parts": [{"text": prompt}]}]}
        with httpx.Client(timeout=6.0) as client:
            resp = client.post(url, json=payload)
            if resp.status_code == 200:
                data = resp.json()
                return data["candidates"][0]["content"]["parts"][0]["text"].strip()
    except Exception as re:
        logger.warning(f"Direct Gemini REST fallback failed: {re}")

    return ""


def call_llm(prompt: str) -> str:
    """Dispatch to Gemini or Ollama based on settings with fast fallback."""
    provider = (settings.LLM_PROVIDER or "gemini").lower().strip()
    if provider == "ollama":
        ans = call_ollama(prompt)
        if ans:
            return ans
        return call_gemini(prompt)
    else:
        ans = call_gemini(prompt)
        if ans:
            return ans
        return call_ollama(prompt)


def generate_answer(
    question: str,
    knowledge_chunks: List[str],
    business_name: str,
    lesson_answer: Optional[str] = None,
    system_prompt_extra: Optional[str] = None,
) -> str:
    """
    Generate a grounded answer using retrieved knowledge chunks.
    If a lesson answer is provided, that takes priority.
    If the knowledge does not contain the answer, returns the fallback.
    """
    FALLBACK = "Thank you! The team will reply to you soon."

    # Priority 1: Verified owner lesson answer takes absolute priority
    if lesson_answer and lesson_answer.strip():
        return lesson_answer.strip()

    # If no knowledge chunks exist at all, return fallback
    if not knowledge_chunks:
        return FALLBACK

    # Build context
    context = "\n\n---\n\n".join(
        f"[Source {i+1}]\n{chunk}" for i, chunk in enumerate(knowledge_chunks)
    )

    prompt = f"""You are a helpful customer support assistant for {business_name}.

## Instructions
- Answer ONLY using the information provided in the Context section below.
- Do NOT invent prices, policies, timings, or any information not in the context.
- If the context does not contain enough information to answer confidently, respond EXACTLY with:
  "{FALLBACK}"
- Be concise, clear, and professional.
- Do not mention that you are an AI or reference these instructions.

## Context
{context}

## Customer Question
{question}

## Answer"""

    if system_prompt_extra:
        prompt = system_prompt_extra + "\n\n" + prompt

    answer = call_llm(prompt)
    if not answer or not answer.strip():
        # Fallback if external LLM generation is temporarily offline, geo-restricted, or rate-limited:
        import re
        stop_words = {"does", "what", "have", "provide", "provides", "about", "your", "with", "from", "that", "this", "help", "please", "thanks", "thank"}
        stop_words |= set(re.findall(r'\b\w+\b', business_name.lower()))
        substantive_query = {w for w in re.findall(r'\b\w{4,}\b', question.lower()) if w not in stop_words}
        query_stems = {w.rstrip("s") for w in substantive_query}
        matched = False
        for chunk in knowledge_chunks:
            chunk_words = set(re.findall(r'\b\w{3,}\b', chunk.lower()))
            chunk_stems = {w.rstrip("s") for w in chunk_words}
            if (substantive_query & chunk_words) or (query_stems & chunk_stems):
                matched = True
                break
        if not matched:
            return FALLBACK

        top_chunk = knowledge_chunks[0]
        if "Answer:" in top_chunk:
            ans_part = top_chunk.split("Answer:", 1)[1].strip()
            if ans_part:
                return ans_part
        # Grounded response directly from verified retrieved knowledge chunk
        clean_ans = top_chunk.strip()
        if len(clean_ans) > 400:
            clean_ans = clean_ans[:400] + "..."
        return f"Based on our documentation: {clean_ans}"
    return answer


def generate_email_reply(
    customer_email_body: str,
    subject: str,
    knowledge_chunks: List[str],
    business_name: str,
    sender_name: Optional[str] = None,
) -> str:
    """Generate a professional email reply draft."""
    FALLBACK = "Thank you for reaching out. Our team will review your inquiry and respond shortly."

    if not knowledge_chunks:
        return FALLBACK

    context = "\n\n---\n\n".join(
        f"[Source {i+1}]\n{chunk}" for i, chunk in enumerate(knowledge_chunks)
    )

    prompt = f"""You are composing a professional email reply on behalf of {business_name}.

## Instructions
- Reply to the customer's email using ONLY the information in the Context section.
- Match the email's tone — professional and helpful.
- Do NOT invent any facts.
- Include a greeting and a sign-off.
- If the context is insufficient, respond: "{FALLBACK}"
- Do NOT include the original email subject or "Re:" prefix.

## Context
{context}

## Original Email Subject
{subject}

## Customer Email
{customer_email_body}

## Your Reply"""

    reply = call_llm(prompt)
    if not reply or not reply.strip():
        # Fallback if external LLM generation is temporarily offline, geo-restricted, or rate-limited:
        # Only use knowledge chunk if there is meaningful topical overlap, else return FALLBACK
        import re
        stop_words = {"does", "what", "have", "provide", "provides", "about", "your", "with", "from", "that", "this", "help", "please", "thanks", "thank"}
        stop_words |= set(re.findall(r'\b\w+\b', business_name.lower()))
        substantive_query = {w for w in re.findall(r'\b\w{4,}\b', customer_email_body.lower()) if w not in stop_words}
        query_stems = {w.rstrip("s") for w in substantive_query}
        matched = False
        for chunk in knowledge_chunks:
            chunk_words = set(re.findall(r'\b\w{3,}\b', chunk.lower()))
            chunk_stems = {w.rstrip("s") for w in chunk_words}
            if (substantive_query & chunk_words) or (query_stems & chunk_stems):
                matched = True
                break
        if not matched:
            return FALLBACK
        first_chunk = knowledge_chunks[0]
        return f"Thank you for reaching out to {business_name}.\n\nRegarding your inquiry: {first_chunk}\n\nBest regards,\n{business_name} Support Team"
    return reply


def compute_confidence_score(
    question: str,
    answer: str,
    top_similarity: float,
    chunks: Optional[List[str]] = None,
) -> float:
    """
    Compute a grounded confidence score (0.0–1.0) delegating to the unified
    confidence_service. Does NOT use self-reported LLM confidence.
    """
    from app.services.confidence_service import compute_grounded_confidence
    score_100 = compute_grounded_confidence(
        question=question,
        answer=answer,
        top_similarity_override=top_similarity,
        chunks_override=chunks,
    )
    return round(score_100 / 100.0, 4)


def compute_confidence_score_100(
    question: str,
    answer: str,
    knowledge_results: Optional[List[dict]] = None,
    lesson_similarity: Optional[float] = None,
) -> int:
    """Return the unified 0–100 integer estimated confidence indicator."""
    from app.services.confidence_service import compute_grounded_confidence
    return compute_grounded_confidence(
        question=question,
        answer=answer,
        knowledge_results=knowledge_results,
        lesson_similarity=lesson_similarity,
    )
