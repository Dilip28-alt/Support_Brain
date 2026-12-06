"""
Daily Summary Email Service & 9:00 AM IST Scheduler (Bonus Feature — Step 17).

Generates and sends a mobile-friendly HTML daily summary email to the business owner
via the business's connected Gmail OAuth (or SMTP) inbox.

Reporting Period:
  - Rolling last 24 hours in IST (Asia/Kolkata), converted to UTC when querying
    database timestamps (at 9:00 AM IST this covers yesterday 9:00 AM -> today 9:00 AM IST).
  - Report date key (`report_date`) is the scheduled run date in IST (YYYY-MM-DD),
    guaranteeing at most one scheduled summary per business per IST day across
    multiple workers, restarts, or overlapping cron triggers.
"""
import asyncio
import base64
import html
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Dict, Any, Optional, Tuple
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError

from app.models.models import (
    Business, User, EmailAccount, EmailMessage, PendingQuestion,
    AnswerFeedback, DailySummaryLog,
    EmailAccountStatus, EmailMessageDirection, EmailMessageStatus,
    PendingQuestionStatus, FeedbackType,
)
from app.services.knowledge_gaps_service import get_knowledge_gaps

logger = logging.getLogger(__name__)
try:
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    IST = timezone(timedelta(hours=5, minutes=30))
MANUAL_COOLDOWN_SECONDS = 15


def get_ist_reporting_window(reference_now_ist: Optional[datetime] = None) -> Tuple[str, str, datetime, datetime]:
    """
    Compute the rolling last-24-hours reporting window in IST.
    - At the 9:00 AM IST scheduled run, this covers yesterday 9:00 AM IST -> today 9:00 AM IST
      (a clean 24-hour cycle with zero gaps or overlaps between consecutive daily emails).
    - When triggered via 'Send Now' or previewed in Analytics, it immediately reflects
      all Auto-Sent emails, Bad Answers, and Knowledge Gaps from the last 24 hours.
    Returns:
      - run_date_str: YYYY-MM-DD of the delivery date in IST (scheduled dedupe key)
      - period_label: Human-readable 24h IST window label
      - start_utc: (now_ist - 24h) converted to UTC
      - end_utc: now_ist converted to UTC
    """
    now_ist = reference_now_ist.astimezone(IST) if reference_now_ist else datetime.now(IST)
    start_ist = now_ist - timedelta(hours=24)

    run_date_str = now_ist.strftime("%Y-%m-%d")
    period_label = (
        f"Last 24h ({start_ist.strftime('%d %b %I:%M %p')} – "
        f"{now_ist.strftime('%d %b %I:%M %p')} IST)"
    )
    return (
        run_date_str,
        period_label,
        start_ist.astimezone(timezone.utc),
        now_ist.astimezone(timezone.utc),
    )


async def compute_daily_summary_metrics(
    db: AsyncSession,
    business_id: UUID,
    reference_now_ist: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Compute accurate daily summary metrics from real PostgreSQL records
    strictly scoped to `business_id`.
    """
    run_date_str, period_label, start_utc, end_utc = get_ist_reporting_window(reference_now_ist)

    # 1. Pending questions (currently open, plus newly created during reporting period)
    open_pending_res = await db.execute(
        select(func.count(PendingQuestion.id)).where(
            PendingQuestion.business_id == business_id,
            PendingQuestion.status == PendingQuestionStatus.open,
        )
    )
    open_pending_count = open_pending_res.scalar() or 0

    new_pending_res = await db.execute(
        select(func.count(PendingQuestion.id)).where(
            PendingQuestion.business_id == business_id,
            PendingQuestion.created_at >= start_utc,
            PendingQuestion.created_at < end_utc,
        )
    )
    new_pending_in_period = new_pending_res.scalar() or 0

    # 2. Emails successfully sent by Auto Mode during the reporting period
    # Count outgoing auto_sent messages with status='sent' to count each reply exactly once
    auto_sent_res = await db.execute(
        select(func.count(EmailMessage.id)).where(
            EmailMessage.business_id == business_id,
            EmailMessage.direction == EmailMessageDirection.outgoing,
            EmailMessage.auto_sent == True,
            EmailMessage.status == EmailMessageStatus.sent,
            EmailMessage.sent_at >= start_utc,
            EmailMessage.sent_at < end_utc,
        )
    )
    auto_sent_count = auto_sent_res.scalar() or 0

    # 3. Bad answers / negative feedback during the reporting period
    bad_answers_res = await db.execute(
        select(func.count(AnswerFeedback.id)).where(
            AnswerFeedback.business_id == business_id,
            AnswerFeedback.feedback_type == FeedbackType.bad,
            AnswerFeedback.created_at >= start_utc,
            AnswerFeedback.created_at < end_utc,
        )
    )
    bad_answers_count = bad_answers_res.scalar() or 0

    # 4. Top knowledge gap for the reporting period (fallback to 7-day open gap if none yesterday)
    period_gaps = await get_knowledge_gaps(
        db=db,
        business_id=business_id,
        limit=1,
        start_utc=start_utc,
        end_utc=end_utc,
        include_resolved=True,
    )
    gap_scope = "reporting_period"
    if period_gaps:
        top_gap = period_gaps[0]
    else:
        recent_gaps = await get_knowledge_gaps(
            db=db,
            business_id=business_id,
            days=7,
            limit=1,
            include_resolved=False,
        )
        top_gap = recent_gaps[0] if recent_gaps else None
        gap_scope = "last_7_days" if top_gap else "none"

    return {
        "report_date_ist": run_date_str,
        "reporting_period": period_label,
        "pending_questions": int(open_pending_count),
        "new_pending_in_period": int(new_pending_in_period),
        "auto_sent_emails": int(auto_sent_count),
        "bad_answers": int(bad_answers_count),
        "top_knowledge_gap": {
            "question": top_gap["question"],
            "occurrences": top_gap["occurrences"],
            "scope": gap_scope,
        } if top_gap else None,
    }


def render_daily_summary_email(
    business_name: str,
    metrics: Dict[str, Any],
    dashboard_url: str = "",
) -> Tuple[str, str, str]:
    """
    Build subject, plain-text body, and mobile-responsive HTML email.
    All dynamic strings are strictly HTML-escaped to prevent unsafe HTML injection.
    """
    safe_biz = html.escape(business_name or "Your Business")
    safe_period = html.escape(metrics.get("reporting_period", ""))
    pending_count = int(metrics.get("pending_questions", 0))
    auto_sent_count = int(metrics.get("auto_sent_emails", 0))
    bad_answers_count = int(metrics.get("bad_answers", 0))
    top_gap = metrics.get("top_knowledge_gap")

    subject = f"Support Brain Daily Summary — {business_name} ({metrics.get('report_date_ist', '')})"

    if top_gap:
        gap_q_raw = top_gap["question"]
        gap_occ = int(top_gap["occurrences"])
        gap_scope_label = (
            "Top gap in last 24 hours" if top_gap.get("scope") == "reporting_period"
            else "Top open gap (last 7 days)"
        )
        recommendation = (
            "Add a verified answer to your Knowledge Brain via Analytics → Knowledge Gaps "
            "so Support Brain can resolve similar customer questions automatically."
        )
    else:
        gap_q_raw = "No unanswered knowledge gaps recorded."
        gap_occ = 0
        gap_scope_label = "Knowledge Brain Coverage"
        recommendation = "Great job! Your Knowledge Brain handled incoming questions cleanly with no open gaps."

    safe_gap_q = html.escape(gap_q_raw)
    safe_gap_scope = html.escape(gap_scope_label)
    safe_rec = html.escape(recommendation)

    plain_text = (
        f"Support Brain Daily Summary — {business_name}\n"
        f"Reporting Period: {metrics.get('reporting_period', '')}\n"
        f"{'=' * 50}\n\n"
        f"• Pending Questions (Open): {pending_count}\n"
        f"• Emails Auto-Sent:         {auto_sent_count}\n"
        f"• Bad Answers / Feedback:   {bad_answers_count}\n"
        f"• Top Knowledge Gap:        {gap_q_raw}"
        + (f" ({gap_occ} occurrences)\n\n" if gap_occ > 0 else "\n\n")
        + f"Recommendation:\n{recommendation}\n"
    )
    if dashboard_url:
        plain_text += f"\nOpen Analytics Dashboard: {dashboard_url.rstrip('/')}/dashboard/analytics\n"

    cta_html = ""
    if dashboard_url:
        safe_url = html.escape(f"{dashboard_url.rstrip('/')}/dashboard/analytics", quote=True)
        cta_html = f"""
        <div style="text-align:center;margin-top:24px;">
          <a href="{safe_url}" style="display:inline-block;background-color:#2563eb;color:#ffffff;text-decoration:none;font-weight:600;font-size:14px;padding:12px 24px;border-radius:10px;">
            Open Analytics &amp; Knowledge Gaps
          </a>
        </div>
        """

    gap_badge = (
        f'<span style="display:inline-block;background:#fef3c7;color:#92400e;font-size:12px;font-weight:600;padding:2px 8px;border-radius:999px;margin-left:8px;">{gap_occ}x asked</span>'
        if gap_occ > 0 else ""
    )

    html_body = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(subject)}</title>
</head>
<body style="margin:0;padding:0;background-color:#f8fafc;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#0f172a;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background-color:#f8fafc;padding:20px 12px;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:600px;background-color:#ffffff;border-radius:16px;border:1px solid #e2e8f0;overflow:hidden;">
          <tr>
            <td style="background:linear-gradient(135deg,#2563eb,#4f46e5);padding:24px 24px;color:#ffffff;">
              <div style="font-size:12px;font-weight:600;text-transform:uppercase;letter-spacing:0.08em;opacity:0.9;">Support Brain · Daily Digest</div>
              <h1 style="margin:6px 0 4px 0;font-size:22px;line-height:1.3;font-weight:700;">{safe_biz}</h1>
              <div style="font-size:13px;opacity:0.9;">Reporting Period: {safe_period}</div>
            </td>
          </tr>
          <tr>
            <td style="padding:24px;">
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0">
                <tr>
                  <td width="33%" style="padding:6px;">
                    <div style="background:#fffbeb;border:1px solid #fde68a;border-radius:12px;padding:14px;text-align:center;">
                      <div style="font-size:11px;font-weight:600;color:#92400e;text-transform:uppercase;">Pending</div>
                      <div style="font-size:26px;font-weight:700;color:#78350f;margin-top:4px;">{pending_count}</div>
                    </div>
                  </td>
                  <td width="33%" style="padding:6px;">
                    <div style="background:#ecfdf5;border:1px solid #a7f3d0;border-radius:12px;padding:14px;text-align:center;">
                      <div style="font-size:11px;font-weight:600;color:#065f46;text-transform:uppercase;">Auto-Sent</div>
                      <div style="font-size:26px;font-weight:700;color:#064e3b;margin-top:4px;">{auto_sent_count}</div>
                    </div>
                  </td>
                  <td width="33%" style="padding:6px;">
                    <div style="background:#fff1f2;border:1px solid #fecdd3;border-radius:12px;padding:14px;text-align:center;">
                      <div style="font-size:11px;font-weight:600;color:#9f1239;text-transform:uppercase;">Bad Answers</div>
                      <div style="font-size:26px;font-weight:700;color:#881337;margin-top:4px;">{bad_answers_count}</div>
                    </div>
                  </td>
                </tr>
              </table>

              <div style="margin-top:20px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:12px;padding:16px;">
                <div style="font-size:12px;font-weight:700;color:#475569;text-transform:uppercase;letter-spacing:0.05em;">
                  Top Knowledge Gap ({safe_gap_scope}){gap_badge}
                </div>
                <p style="margin:8px 0 0 0;font-size:15px;font-weight:600;color:#0f172a;line-height:1.5;">
                  &ldquo;{safe_gap_q}&rdquo;
                </p>
                <p style="margin:10px 0 0 0;font-size:13px;color:#475569;line-height:1.5;">
                  <strong>Recommendation:</strong> {safe_rec}
                </p>
              </div>
              {cta_html}
            </td>
          </tr>
          <tr>
            <td style="padding:16px 24px;background:#f8fafc;border-top:1px solid #e2e8f0;font-size:11px;color:#64748b;text-align:center;">
              Sent automatically by Support Brain · Daily 9:00 AM IST Report
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""

    return subject, plain_text, html_body


def _dispatch_html_email_sync(
    account: EmailAccount,
    to_email: str,
    subject: str,
    plain_text: str,
    html_body: str,
) -> None:
    """Send multipart plain+HTML email using the business's connected Gmail OAuth or SMTP inbox."""
    is_smtp_imap = False
    if account.encrypted_access_token:
        from app.utils.encryption import decrypt_token
        try:
            raw_creds = json.loads(decrypt_token(account.encrypted_access_token))
            if raw_creds.get("provider") == "smtp_imap":
                is_smtp_imap = True
        except Exception:
            pass

    if is_smtp_imap:
        import smtplib
        from app.utils.encryption import decrypt_token
        creds = json.loads(decrypt_token(account.encrypted_access_token))
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = account.email_address
        msg["To"] = to_email
        msg.attach(MIMEText(plain_text, "plain", "utf-8"))
        msg.attach(MIMEText(html_body, "html", "utf-8"))

        smtp_port = int(creds.get("smtp_port", 587))
        if smtp_port == 465:
            server = smtplib.SMTP_SSL(creds["smtp_host"], smtp_port, timeout=15)
        else:
            server = smtplib.SMTP(creds["smtp_host"], smtp_port, timeout=15)
            server.starttls()
        server.login(creds["username"], creds["password"])
        server.send_message(msg)
        server.quit()
        return

    # Gmail OAuth API
    from app.email.gmail_service import _build_gmail_service
    service, _ = _build_gmail_service(account)

    msg = MIMEMultipart("alternative")
    msg["to"] = to_email
    msg["from"] = account.email_address
    msg["subject"] = subject
    msg.attach(MIMEText(plain_text, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("utf-8")
    service.users().messages().send(userId="me", body={"raw": raw}).execute()


async def send_daily_summary(
    db: AsyncSession,
    business_id: UUID,
    trigger_type: str = "manual",
    reference_now_ist: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Generate and send the daily summary email for a single business.
    - `trigger_type == "scheduled"`: Enforces DB-level once-per-day lock via
      `uq_daily_summary_scheduled_once`. Never duplicates across workers/restarts.
    - `trigger_type == "manual"`: Keeps scheduled delivery state untouched,
      enforces a short 15s cooldown to prevent accidental repeated double-clicks.
    """
    if trigger_type not in ("scheduled", "manual"):
        raise ValueError("trigger_type must be 'scheduled' or 'manual'")

    biz_res = await db.execute(select(Business).where(Business.id == business_id))
    business = biz_res.scalar_one_or_none()
    if not business:
        raise ValueError("Business not found")

    # Find connected email account
    acc_res = await db.execute(
        select(EmailAccount).where(
            EmailAccount.business_id == business_id,
            EmailAccount.status == EmailAccountStatus.connected,
        )
    )
    account = acc_res.scalars().first()
    if not account:
        raise ValueError("No connected Gmail or email account found for this business. Connect Gmail in Email Inbox first.")

    # Resolve recipient email (configured daily_summary_email > owner email > connected email)
    owner_res = await db.execute(
        select(User).where(
            User.business_id == business_id,
            User.is_owner == True,
            User.is_active == True,
        )
    )
    owner = owner_res.scalars().first()
    recipient = (
        (business.daily_summary_email or "").strip()
        or (owner.email if owner else "")
        or account.email_address
    )

    metrics = await compute_daily_summary_metrics(db, business_id, reference_now_ist=reference_now_ist)
    report_date = metrics["report_date_ist"]

    # Manual anti-double-send cooldown guard (separate from scheduled state)
    if trigger_type == "manual":
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=MANUAL_COOLDOWN_SECONDS)
        recent_manual = await db.execute(
            select(DailySummaryLog).where(
                DailySummaryLog.business_id == business_id,
                DailySummaryLog.trigger_type == "manual",
                DailySummaryLog.status.in_(["pending", "sent"]),
                DailySummaryLog.created_at >= cutoff,
            )
        )
        if recent_manual.scalars().first():
            raise ValueError(
                f"A summary email was just sent. Please wait {MANUAL_COOLDOWN_SECONDS} seconds before sending again."
            )

    # Create delivery log row BEFORE sending (acquires unique lock for scheduled runs)
    log_entry = DailySummaryLog(
        id=uuid.uuid4(),
        business_id=business_id,
        report_date=report_date,
        trigger_type=trigger_type,
        recipient_email=recipient,
        status="pending",
        metrics_json=json.dumps(metrics),
    )
    db.add(log_entry)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return {
            "status": "already_sent",
            "report_date": report_date,
            "recipient_email": recipient,
            "trigger_type": trigger_type,
            "metrics": metrics,
            "message": f"Scheduled daily summary for {report_date} was already sent or is in progress.",
        }

    from app.config import get_settings
    dashboard_url = get_settings().effective_frontend_url
    subject, plain_text, html_body = render_daily_summary_email(
        business_name=business.name,
        metrics=metrics,
        dashboard_url=dashboard_url,
    )

    # Dispatch via Gmail / SMTP in threadpool so FastAPI event loop is never blocked
    try:
        await asyncio.to_thread(
            _dispatch_html_email_sync,
            account,
            recipient,
            subject,
            plain_text,
            html_body,
        )
        log_entry.status = "sent"
        log_entry.sent_at = datetime.now(timezone.utc)
        await db.commit()
        return {
            "status": "sent",
            "log_id": str(log_entry.id),
            "report_date": report_date,
            "recipient_email": recipient,
            "trigger_type": trigger_type,
            "metrics": metrics,
            "message": f"Daily summary email sent successfully to {recipient}.",
        }
    except Exception as e:
        logger.error(f"Daily summary send failed for business {business_id}: {e}", exc_info=True)
        log_entry.status = "failed"
        log_entry.error_message = str(e)[:500]
        await db.commit()
        raise RuntimeError(f"Failed to send daily summary email: {str(e)}")


async def run_scheduled_daily_summaries(
    db: AsyncSession,
    reference_now_ist: Optional[datetime] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """
    Execute scheduled 9:00 AM IST daily summaries for all eligible active businesses.
    - When `force=False`, only runs if current IST time >= 09:00.
    - Safe against multiple workers, restarts, and overlapping executions via DB unique index.
    """
    now_ist = reference_now_ist.astimezone(IST) if reference_now_ist else datetime.now(IST)
    if not force and now_ist.hour < 9:
        return {
            "status": "skipped_before_schedule",
            "ist_time": now_ist.isoformat(),
            "processed": 0,
        }

    biz_res = await db.execute(
        select(Business).where(
            Business.is_active == True,
            Business.daily_summary_enabled == True,
        )
    )
    businesses = biz_res.scalars().all()
    today_date_str = now_ist.strftime("%Y-%m-%d")

    # Pre-fetch businesses that already attempted a scheduled run today (sent, pending, or failed)
    # so broken/expired OAuth accounts do NOT spam retries every 60 seconds.
    attempted_biz_ids = set()
    if not force:
        att_res = await db.execute(
            select(DailySummaryLog.business_id).where(
                DailySummaryLog.report_date == today_date_str,
                DailySummaryLog.trigger_type == "scheduled",
                DailySummaryLog.status.in_(["pending", "sent", "failed"]),
            )
        )
        attempted_biz_ids = {row[0] for row in att_res.fetchall()}

    results = {"sent": 0, "already_sent": 0, "skipped_no_account": 0, "failed": 0, "details": []}
    for biz in businesses:
        if not force and biz.id in attempted_biz_ids:
            results["already_sent"] += 1
            continue

        acc_res = await db.execute(
            select(EmailAccount).where(
                EmailAccount.business_id == biz.id,
                EmailAccount.status == EmailAccountStatus.connected,
            )
        )
        account = acc_res.scalars().first()
        if not account:
            results["skipped_no_account"] += 1
            continue

        # Skip incomplete Gmail accounts that have neither SMTP creds nor a refresh token
        is_smtp = False
        if account.encrypted_access_token:
            from app.utils.encryption import decrypt_token
            try:
                raw_creds = json.loads(decrypt_token(account.encrypted_access_token))
                if raw_creds.get("provider") == "smtp_imap":
                    is_smtp = True
            except Exception:
                pass
        if not is_smtp and not account.encrypted_refresh_token:
            results["skipped_no_account"] += 1
            continue

        try:
            res = await send_daily_summary(
                db=db,
                business_id=biz.id,
                trigger_type="scheduled",
                reference_now_ist=now_ist,
            )
            st = res.get("status")
            if st == "sent":
                results["sent"] += 1
            elif st == "already_sent":
                results["already_sent"] += 1
            results["details"].append({"business_id": str(biz.id), "status": st})
        except Exception as e:
            results["failed"] += 1
            results["details"].append({"business_id": str(biz.id), "status": "failed", "error": str(e)[:200]})

    return {
        "status": "completed",
        "ist_time": now_ist.isoformat(),
        **results,
    }


async def daily_summary_scheduler_loop(stop_event: asyncio.Event):
    """
    Non-blocking background scheduler loop started in FastAPI lifespan.
    Checks every 60 seconds whether it is >= 9:00 AM IST and triggers any unsent
    daily summaries safely (deduplicated at PostgreSQL level).
    """
    from app.database import AsyncSessionLocal
    logger.info("🕒 Daily Summary 9:00 AM IST scheduler started.")
    while not stop_event.is_set():
        try:
            now_ist = datetime.now(IST)
            if now_ist.hour >= 9:
                async with AsyncSessionLocal() as session:
                    summary_res = await run_scheduled_daily_summaries(session, reference_now_ist=now_ist)
                    if summary_res.get("sent", 0) > 0:
                        logger.info(f"📧 Scheduled daily summary run: {summary_res}")
        except Exception as e:
            logger.warning(f"Daily summary scheduler tick error: {e}")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=60.0)
        except asyncio.TimeoutError:
            continue
    logger.info("🕒 Daily Summary scheduler stopped.")
