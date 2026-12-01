"""
Chat Spam Guard Rate-Limiting Service (Bonus Feature — Step 18).

Enforces a strict rolling 60-second limit of at most 10 chat questions per
visitor per business across all workers/instances using PostgreSQL (`chat_rate_limits`),
with a safe in-memory fallback if rate-limit DB storage encounters a transient error.
"""
import hashlib
import logging
import re
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Tuple
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, delete

from app.models.models import ChatRateLimit

logger = logging.getLogger(__name__)

MAX_QUESTIONS_PER_WINDOW = 10
WINDOW_SECONDS = 60
FRIENDLY_RATE_LIMIT_MESSAGE = (
    "You've asked too many questions in a short time. "
    "Please wait a minute before asking another question."
)

VISITOR_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{16,64}$")

# Safe in-memory fallback store used ONLY if DB rate-limit storage fails
_fallback_windows: Dict[Tuple[str, str], deque] = {}


def extract_client_ip(request: Optional[Request]) -> str:
    """Safely extract client IP respecting Render/Vercel proxy X-Forwarded-For."""
    if request is None:
        return "unknown"
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        first_ip = forwarded.split(",")[0].strip()
        if first_ip:
            return first_ip
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def validate_visitor_id(raw_visitor_id: Optional[str]) -> Optional[str]:
    """Validate visitor_id format; reject arbitrary/malformed strings."""
    if not raw_visitor_id or not isinstance(raw_visitor_id, str):
        return None
    cleaned = raw_visitor_id.strip()
    if VISITOR_ID_PATTERN.match(cleaned):
        return cleaned
    return None


def build_visitor_key(
    request: Optional[Request],
    visitor_id: Optional[str] = None,
) -> str:
    """
    Build a hashed visitor key (never exposes IP or raw PII in DB):
    - Checks `X-Visitor-Id` header or explicit `visitor_id` body field.
    - If a valid visitor_id (16-64 safe chars) is present, binds it with client IP
      so distinct visitors from the same IP remain independent while preventing
      trivial cross-IP token reuse.
    - If omitted or invalid (e.g., direct curl/API call), keys strictly on client IP
      so direct API callers cannot bypass the rate limit.
    """
    client_ip = extract_client_ip(request)
    header_vid = request.headers.get("x-visitor-id") if request else None
    valid_vid = validate_visitor_id(header_vid) or validate_visitor_id(visitor_id)

    if valid_vid:
        raw_identity = f"vid:{client_ip}:{valid_vid}"
    else:
        raw_identity = f"ip:{client_ip}"

    return hashlib.sha256(raw_identity.encode("utf-8")).hexdigest()


def _check_fallback_memory_limit(
    business_id: UUID,
    visitor_key: str,
    max_requests: int = MAX_QUESTIONS_PER_WINDOW,
    window_seconds: int = WINDOW_SECONDS,
) -> Tuple[bool, int]:
    """Fallback rolling-window limiter in memory if PostgreSQL storage errors."""
    now = time.monotonic()
    key = (str(business_id), visitor_key)
    dq = _fallback_windows.setdefault(key, deque())
    cutoff = now - window_seconds
    while dq and dq[0] <= cutoff:
        dq.popleft()
    if len(dq) >= max_requests:
        retry_after = max(1, int(window_seconds - (now - dq[0])) + 1)
        return False, retry_after
    dq.append(now)
    return True, 0


async def check_and_record_chat_rate_limit(
    db: AsyncSession,
    business_id: UUID,
    visitor_key: str,
    max_requests: int = MAX_QUESTIONS_PER_WINDOW,
    window_seconds: int = WINDOW_SECONDS,
    now_utc: Optional[datetime] = None,
) -> Tuple[bool, int]:
    """
    Shared PostgreSQL rolling 60-second window rate limiter.
    Returns `(allowed: bool, retry_after_seconds: int)`.

    - Scoped strictly to `(business_id, visitor_key)` so Business A traffic
      never impacts Business B and Visitor A never impacts Visitor B.
    - Shared across all backend workers and Render restarts.
    - Falls back safely to in-memory sliding window if DB storage fails.
    """
    now = now_utc or datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=window_seconds)
    cleanup_cutoff = now - timedelta(seconds=window_seconds * 2)

    try:
        # Count requests inside the rolling window
        count_res = await db.execute(
            select(func.count(ChatRateLimit.id)).where(
                ChatRateLimit.business_id == business_id,
                ChatRateLimit.visitor_key == visitor_key,
                ChatRateLimit.created_at > cutoff,
            )
        )
        current_count = count_res.scalar() or 0

        if current_count >= max_requests:
            # Find oldest active request in window to compute accurate Retry-After
            oldest_res = await db.execute(
                select(func.min(ChatRateLimit.created_at)).where(
                    ChatRateLimit.business_id == business_id,
                    ChatRateLimit.visitor_key == visitor_key,
                    ChatRateLimit.created_at > cutoff,
                )
            )
            oldest_ts = oldest_res.scalar()
            if oldest_ts:
                elapsed = (now - oldest_ts).total_seconds()
                retry_after = max(1, int(window_seconds - elapsed) + 1)
            else:
                retry_after = window_seconds
            return False, retry_after

        # Record this allowed request
        entry = ChatRateLimit(
            id=uuid.uuid4(),
            business_id=business_id,
            visitor_key=visitor_key,
            created_at=now,
        )
        db.add(entry)

        # Opportunistically clean up stale entries for this visitor older than 2x window
        await db.execute(
            delete(ChatRateLimit).where(
                ChatRateLimit.business_id == business_id,
                ChatRateLimit.visitor_key == visitor_key,
                ChatRateLimit.created_at <= cleanup_cutoff,
            )
        )
        await db.commit()
        return True, 0
    except Exception as e:
        logger.warning(f"Chat rate-limit DB storage error ({e}); using safe in-memory fallback.")
        try:
            await db.rollback()
        except Exception:
            pass
        return _check_fallback_memory_limit(
            business_id=business_id,
            visitor_key=visitor_key,
            max_requests=max_requests,
            window_seconds=window_seconds,
        )
