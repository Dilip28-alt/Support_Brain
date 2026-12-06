"""
Analytics routes — weekly statistics from real PostgreSQL data.
"""
from fastapi import APIRouter, Depends, HTTPException, Header
from pydantic import BaseModel, Field
from typing import List, Optional
from uuid import UUID
import hmac
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, text
from datetime import datetime, timedelta, timezone

from app.database import get_db
from app.models.models import (
    User, Message, AnswerFeedback, PendingQuestion,
    Lesson, LessonUsage, FeedbackType, PendingQuestionStatus,
    MessageRole, DailySummaryLog
)
from app.schemas.lessons import AnalyticsSummary, WeeklyStats
from app.services.knowledge_gaps_service import get_knowledge_gaps, add_knowledge_gap_answer
from app.services.daily_summary_service import (
    compute_daily_summary_metrics,
    send_daily_summary,
    run_scheduled_daily_summaries,
)
from app.utils.auth import get_current_active_user
from app.config import get_settings

router = APIRouter(prefix="/api/analytics", tags=["analytics"])


@router.get("/summary", response_model=AnalyticsSummary)
async def get_summary(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    bid = str(current_user.business_id)

    # 1 single round-trip for all summary metrics
    summary_sql = text("""
        SELECT
            (SELECT COUNT(*) FROM messages WHERE business_id = :bid AND role = 'assistant') AS total_ai,
            (
                (SELECT COUNT(*) FROM pending_questions WHERE business_id = :bid AND status = 'resolved' AND owner_answer IS NOT NULL)
                +
                (SELECT COUNT(*) FROM messages m WHERE m.business_id = :bid AND m.role = 'owner' 
                 AND NOT EXISTS (
                     SELECT 1 FROM pending_questions pq 
                     WHERE pq.business_id = :bid AND pq.conversation_id = m.conversation_id AND pq.status = 'resolved'
                 ))
            ) AS total_owner,
            (SELECT COUNT(*) FROM messages WHERE business_id = :bid AND role = 'user') AS total_q,
            (SELECT COUNT(*) FROM answer_feedback WHERE business_id = :bid AND feedback_type = 'good') AS good,
            (SELECT COUNT(*) FROM answer_feedback WHERE business_id = :bid AND feedback_type = 'bad') AS bad,
            (SELECT COUNT(*) FROM pending_questions WHERE business_id = :bid AND status = 'open') AS pending,
            (SELECT COUNT(*) FROM lessons WHERE business_id = :bid) AS lessons_created,
            (SELECT COUNT(*) FROM lesson_usage WHERE business_id = :bid) AS lessons_used
    """)
    res = await db.execute(summary_sql, {"bid": bid})
    row = res.fetchone()

    total_ai = row.total_ai or 0
    total_owner = row.total_owner or 0
    total_q = row.total_q or 0
    good = row.good or 0
    bad = row.bad or 0
    pending = row.pending or 0
    lessons_created = row.lessons_created or 0
    lessons_used = row.lessons_used or 0

    # Fast weekly trends
    weekly_trends = await _get_weekly_trends_fast(db, bid)

    return AnalyticsSummary(
        total_questions=total_q,
        total_ai_answers=total_ai,
        total_owner_answers=total_owner,
        good_answers=good,
        bad_answers=bad,
        pending_questions=pending,
        lessons_created=lessons_created,
        lessons_used=lessons_used,
        weekly_trends=weekly_trends,
    )


async def _get_weekly_trends_fast(db: AsyncSession, business_id: str) -> list:
    """Generate weekly stats for the last 8 weeks efficiently."""
    now = datetime.now(timezone.utc)
    eight_weeks_ago = (now - timedelta(weeks=8)).replace(hour=0, minute=0, second=0, microsecond=0)

    # Pre-fetch weekly aggregates in grouped queries
    msg_sql = text("""
        SELECT 
            date_trunc('week', created_at) AS wk,
            SUM(CASE WHEN role = 'user' THEN 1 ELSE 0 END) AS total_q,
            SUM(CASE WHEN role = 'assistant' THEN 1 ELSE 0 END) AS ai_ans,
            SUM(CASE WHEN role = 'owner' THEN 1 ELSE 0 END) AS owner_ans
        FROM messages
        WHERE business_id = :bid AND created_at >= :start
        GROUP BY 1
    """)
    fb_sql = text("""
        SELECT 
            date_trunc('week', created_at) AS wk,
            SUM(CASE WHEN feedback_type = 'good' THEN 1 ELSE 0 END) AS good,
            SUM(CASE WHEN feedback_type = 'bad' THEN 1 ELSE 0 END) AS bad
        FROM answer_feedback
        WHERE business_id = :bid AND created_at >= :start
        GROUP BY 1
    """)
    pq_sql = text("""
        SELECT 
            date_trunc('week', created_at) AS wk,
            COUNT(*) AS pend
        FROM pending_questions
        WHERE business_id = :bid AND created_at >= :start
        GROUP BY 1
    """)
    pq_res_sql = text("""
        SELECT 
            date_trunc('week', resolved_at) AS wk,
            COUNT(*) AS owner_res
        FROM pending_questions
        WHERE business_id = :bid AND status = 'resolved' AND owner_answer IS NOT NULL AND resolved_at >= :start
        GROUP BY 1
    """)
    l_sql = text("""
        SELECT 
            date_trunc('week', created_at) AS wk,
            COUNT(*) AS lc
        FROM lessons
        WHERE business_id = :bid AND created_at >= :start
        GROUP BY 1
    """)
    lu_sql = text("""
        SELECT 
            date_trunc('week', created_at) AS wk,
            COUNT(*) AS lu
        FROM lesson_usage
        WHERE business_id = :bid AND created_at >= :start
        GROUP BY 1
    """)

    params = {"bid": business_id, "start": eight_weeks_ago}
    msg_rows = (await db.execute(msg_sql, params)).fetchall()
    fb_rows = (await db.execute(fb_sql, params)).fetchall()
    pq_rows = (await db.execute(pq_sql, params)).fetchall()
    pq_res_rows = (await db.execute(pq_res_sql, params)).fetchall()
    l_rows = (await db.execute(l_sql, params)).fetchall()
    lu_rows = (await db.execute(lu_sql, params)).fetchall()

    def to_map(rows, *keys):
        m = {}
        for r in rows:
            if r.wk:
                k = r.wk.strftime("%Y-%m-%d")
                m[k] = {key: getattr(r, key, 0) or 0 for key in keys}
        return m

    msg_map = to_map(msg_rows, "total_q", "ai_ans", "owner_ans")
    fb_map = to_map(fb_rows, "good", "bad")
    pq_map = to_map(pq_rows, "pend")
    pq_res_map = to_map(pq_res_rows, "owner_res")
    l_map = to_map(l_rows, "lc")
    lu_map = to_map(lu_rows, "lu")

    weeks = []
    for i in range(7, -1, -1):
        week_start = (now - timedelta(weeks=i)).replace(
            hour=0, minute=0, second=0, microsecond=0
        ) - timedelta(days=now.weekday())
        k = week_start.strftime("%Y-%m-%d")

        weeks.append(WeeklyStats(
            week_start=k,
            total_questions=msg_map.get(k, {}).get("total_q", 0),
            ai_answered=msg_map.get(k, {}).get("ai_ans", 0),
            owner_answered=max(msg_map.get(k, {}).get("owner_ans", 0), pq_res_map.get(k, {}).get("owner_res", 0)),
            good_answers=fb_map.get(k, {}).get("good", 0),
            bad_answers=fb_map.get(k, {}).get("bad", 0),
            pending=pq_map.get(k, {}).get("pend", 0),
            lessons_created=l_map.get(k, {}).get("lc", 0),
            lessons_used=lu_map.get(k, {}).get("lu", 0),
        ))

    return weeks


# ─────────────────────── Feature 16: Knowledge Gaps ───────────────────────

class KnowledgeGapAddAnswerRequest(BaseModel):
    question: str = Field(..., min_length=2, max_length=2000)
    answer: str = Field(..., min_length=2, max_length=5000)
    pending_question_ids: Optional[List[UUID]] = None


@router.get("/knowledge-gaps")
async def list_knowledge_gaps(
    days: int = 7,
    limit: int = 5,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Top unanswered questions routed to Pending due to insufficient knowledge in the last N days (IST)."""
    safe_days = max(1, min(90, days))
    safe_limit = max(1, min(20, limit))
    gaps = await get_knowledge_gaps(
        db=db,
        business_id=current_user.business_id,
        days=safe_days,
        limit=safe_limit,
    )
    return {
        "days": safe_days,
        "timezone": "Asia/Kolkata",
        "gaps": [
            {
                "question": g["question"],
                "occurrences": g["occurrences"],
                "pending_question_ids": g["pending_question_ids"],
                "sources": g["sources"],
                "latest_asked_at": g["latest_asked_at"].isoformat() if g["latest_asked_at"] else None,
            }
            for g in gaps
        ],
    }


@router.post("/knowledge-gaps/add-answer", status_code=201)
async def add_answer_for_knowledge_gap(
    data: KnowledgeGapAddAnswerRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Save owner's answer for a Knowledge Gap into Knowledge Brain + Lesson with embeddings."""
    try:
        return await add_knowledge_gap_answer(
            db=db,
            business_id=current_user.business_id,
            question=data.question,
            answer=data.answer,
            pending_question_ids=data.pending_question_ids,
        )
    except ValueError as ve:
        raise HTTPException(422, str(ve))
    except Exception as e:
        raise HTTPException(500, f"Failed to add answer to Brain: {str(e)}")


# ─────────────────────── Feature 17: Daily Summary Email ───────────────────────

@router.get("/daily-summary/preview")
async def preview_daily_summary(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Return accurate daily summary metrics and recent delivery logs for this business."""
    metrics = await compute_daily_summary_metrics(db, current_user.business_id)
    logs_res = await db.execute(
        select(DailySummaryLog)
        .where(DailySummaryLog.business_id == current_user.business_id)
        .order_by(DailySummaryLog.created_at.desc())
        .limit(5)
    )
    logs = logs_res.scalars().all()
    return {
        "metrics": metrics,
        "schedule": "Daily at 9:00 AM IST (Asia/Kolkata)",
        "recent_deliveries": [
            {
                "id": str(l.id),
                "report_date": l.report_date,
                "trigger_type": l.trigger_type,
                "recipient_email": l.recipient_email,
                "status": l.status,
                "error_message": l.error_message,
                "created_at": l.created_at.isoformat() if l.created_at else None,
                "sent_at": l.sent_at.isoformat() if l.sent_at else None,
            }
            for l in logs
        ],
    }


@router.post("/daily-summary/send-now")
async def send_daily_summary_now(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    """Manually trigger the daily summary email ('Send now') without altering scheduled delivery state."""
    try:
        return await send_daily_summary(
            db=db,
            business_id=current_user.business_id,
            trigger_type="manual",
        )
    except ValueError as ve:
        msg = str(ve)
        status_code = 429 if "wait" in msg.lower() else 400
        raise HTTPException(status_code, msg)
    except RuntimeError as re_err:
        raise HTTPException(500, str(re_err))


@router.post("/daily-summary/run-scheduled")
async def trigger_scheduled_daily_summaries(
    force: bool = False,
    x_cron_secret: Optional[str] = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """
    External cron endpoint (e.g., GitHub Actions at 03:30 UTC / 9:00 AM IST).
    Requires X-Cron-Secret header matching CRON_SECRET (or APP_SECRET_KEY if CRON_SECRET unset).
    DB unique constraint guarantees zero duplicate sends even if in-app scheduler also ran.
    """
    settings = get_settings()
    expected = (settings.CRON_SECRET or settings.APP_SECRET_KEY or "").strip()
    if not expected or not x_cron_secret or not hmac.compare_digest(x_cron_secret.strip(), expected):
        raise HTTPException(403, "Unauthorized cron trigger")

    return await run_scheduled_daily_summaries(db=db, force=force)
