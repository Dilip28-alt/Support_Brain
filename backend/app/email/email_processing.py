"""
Unified email processing pipeline for Support Brain.
Handles AI draft generation from Knowledge Brain + Lessons, Review vs. Auto mode,
email threading, duplicate prevention, and full bidirectional audit logging.
"""
from typing import List, Optional
from uuid import UUID
import uuid
from datetime import datetime, timezone
import json
import logging

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.models.models import (
    EmailAccount, EmailMessage, EmailMessageDirection,
    EmailMessageStatus, EmailProcessingMode, PendingQuestion,
    PendingQuestionSource, PendingQuestionStatus, Business, Lesson,
    EmailProcessingLog
)
from app.ai.gemini_client import generate_email_reply, compute_confidence_score_100
from app.ai.search import search_knowledge, search_lessons
from app.services.safety_service import detect_sensitive_words
from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()


def format_reply_subject(original_subject: Optional[str]) -> str:
    """Format subject for reply, avoiding stacking Re: Re:."""
    subj = (original_subject or "Inquiry").strip()
    if not subj.lower().startswith("re:"):
        return f"Re: {subj}"
    return subj


async def process_incoming_emails(
    db: AsyncSession,
    emails: List[EmailMessage],
    business: Business,
    account: EmailAccount,
) -> None:
    """
    RAG pipeline for incoming customer emails.
    Generates draft from Lessons + Knowledge Brain and enforces Review vs. Auto mode.
    """
    for email_msg in emails:
        from app.utils.html_utils import extract_readable_email_text
        body = extract_readable_email_text(
            body_text=email_msg.body_text,
            body_html=email_msg.body_html,
            subject=email_msg.subject,
        )
        # Ensure email_msg.body_text is clean and readable
        if not email_msg.body_text or body != email_msg.body_text:
            email_msg.body_text = body
        if not body.strip():
            continue

        # 0. Safety check FIRST (Feature 15): Never-auto-send sensitive words
        matched_sensitive = detect_sensitive_words(
            subject=email_msg.subject,
            body=body,
            configured_words=business.never_auto_send_words,
        )
        email_msg.sensitive_words_triggered = json.dumps(matched_sensitive) if matched_sensitive else None

        # 1. Search lessons first (highest priority)
        lessons = await search_lessons(db, business.id, body[:1000])
        lesson_answer = None
        lesson_similarity = None
        if lessons:
            lesson_answer = lessons[0]["corrected_answer"]
            lesson_similarity = lessons[0].get("similarity", 0.95)

        # 2. Search knowledge chunks
        knowledge_results = await search_knowledge(db, business.id, body[:1000])
        chunks = [r["content"] for r in knowledge_results]

        # 3. Generate grounded draft reply & compute 0-100 confidence score (Feature 14)
        fallback_reply = "Thank you for reaching out. Our team will review your inquiry and respond shortly."
        if lesson_answer:
            draft = f"Thank you for contacting {business.name}.\n\n{lesson_answer}\n\nBest regards,\n{business.name} Support Team"
            confidence_pct = compute_confidence_score_100(
                question=body,
                answer=draft,
                lesson_similarity=lesson_similarity,
            )
        elif chunks:
            draft = generate_email_reply(
                customer_email_body=body,
                subject=email_msg.subject or "",
                knowledge_chunks=chunks,
                business_name=business.name,
            )
            confidence_pct = compute_confidence_score_100(
                question=body,
                answer=draft,
                knowledge_results=knowledge_results,
            )
            if draft.strip() == fallback_reply:
                confidence_pct = 0
        else:
            draft = fallback_reply
            confidence_pct = 0

        email_msg.draft_reply = draft
        email_msg.confidence_score = confidence_pct

        # Helper to route to Pending Questions without creating duplicates
        async def _route_to_pending(reason: str, flagged_words: Optional[List[str]] = None):
            if email_msg.pending_question_id:
                return
            pending = PendingQuestion(
                business_id=business.id,
                source=PendingQuestionSource.email,
                email_message_id=email_msg.id,
                customer_question=body[:1000],
                customer_name=email_msg.sender,
                customer_email=email_msg.sender,
                confidence_score=confidence_pct,
                flagged_sensitive_words=json.dumps(flagged_words) if flagged_words else None,
                routing_reason=reason,
            )
            db.add(pending)
            await db.flush()
            email_msg.pending_question_id = pending.id

        # 4. Enforce Safety Rule Priority (Sensitive Words ALWAYS override confidence threshold & Auto Mode)
        if matched_sensitive:
            email_msg.status = EmailMessageStatus.draft
            email_msg.auto_sent = False
            await _route_to_pending(reason="sensitive_word", flagged_words=matched_sensitive)
            db.add(EmailProcessingLog(
                business_id=business.id,
                email_account_id=account.id,
                gmail_message_id=email_msg.gmail_message_id,
                action="blocked_sensitive_word",
                status="skipped",
                details=f"Blocked auto-send due to sensitive words: {', '.join(matched_sensitive)} (confidence={confidence_pct})",
            ))
            logger.info(
                f"Sensitive word(s) {matched_sensitive} detected in email {email_msg.id}; "
                f"blocked auto-send and routed to Pending (confidence={confidence_pct})"
            )
            continue

        # 5. Enforce processing mode & business confidence threshold (0-100)
        threshold = business.confidence_threshold if business.confidence_threshold is not None else 70
        if account.processing_mode == EmailProcessingMode.auto:
            if confidence_pct >= threshold and draft.strip() != fallback_reply:
                # Auto mode with confidence >= threshold and zero sensitive words: dispatch reply
                try:
                    await dispatch_email_reply(
                        db=db,
                        account=account,
                        email_msg=email_msg,
                        reply_body=draft,
                        business_name=business.name,
                        is_auto=True,
                        business=business,
                    )
                    email_msg.status = EmailMessageStatus.sent
                    email_msg.auto_sent = True
                    email_msg.sent_at = datetime.now(timezone.utc)
                    db.add(EmailProcessingLog(
                        business_id=business.id,
                        email_account_id=account.id,
                        gmail_message_id=email_msg.gmail_message_id,
                        action="auto_sent",
                        status="success",
                        details=f"Auto-sent reply (confidence={confidence_pct} >= threshold={threshold})",
                    ))
                    logger.info(
                        f"Auto-sent email reply to {email_msg.sender} "
                        f"(confidence={confidence_pct} >= threshold={threshold})"
                    )
                except Exception as e:
                    logger.error(f"Auto-send failed ({e}), saving as draft and queuing to pending")
                    email_msg.status = EmailMessageStatus.draft
                    email_msg.auto_sent = False
                    await _route_to_pending(reason="auto_send_failed")
                    db.add(EmailProcessingLog(
                        business_id=business.id,
                        email_account_id=account.id,
                        gmail_message_id=email_msg.gmail_message_id,
                        action="auto_send_error",
                        status="failed",
                        details=str(e)[:500],
                    ))
            else:
                # Auto mode but confidence below threshold: queue into Pending Questions
                email_msg.status = EmailMessageStatus.draft
                email_msg.auto_sent = False
                await _route_to_pending(reason="low_confidence")
                db.add(EmailProcessingLog(
                    business_id=business.id,
                    email_account_id=account.id,
                    gmail_message_id=email_msg.gmail_message_id,
                    action="moved_to_pending",
                    status="skipped",
                    details=f"Confidence {confidence_pct} < threshold {threshold}",
                ))
                logger.info(
                    f"Low confidence ({confidence_pct} < {threshold}) email sent to Pending Questions"
                )
        else:
            # Review mode: owner reviews draft before sending (never auto-sends)
            email_msg.status = EmailMessageStatus.draft
            email_msg.auto_sent = False


async def dispatch_email_reply(
    db: AsyncSession,
    account: EmailAccount,
    email_msg: EmailMessage,
    reply_body: str,
    business_name: str,
    is_auto: bool = False,
    business: Optional[Business] = None,
) -> EmailMessage:
    """
    Sends the reply via Gmail API or SMTP depending on account provider.
    Maintains threading, prevents duplicate sends, enforces sensitive-word safety
    on all auto-send pathways, and saves outgoing message record.
    """
    # Guard 1: Never send the same reply twice
    if email_msg.status == EmailMessageStatus.sent:
        raise ValueError("This email has already been replied to. Duplicate sending is not allowed.")

    # Guard 2: Defense-in-depth safety rule — NO auto-send pathway may bypass sensitive words
    if is_auto:
        biz = business
        if biz is None:
            biz_res = await db.execute(select(Business).where(Business.id == account.business_id))
            biz = biz_res.scalar_one_or_none()
        if biz:
            matched = detect_sensitive_words(
                subject=email_msg.subject,
                body=email_msg.body_text or email_msg.body_html,
                configured_words=biz.never_auto_send_words,
            )
            if matched:
                raise ValueError(
                    f"Auto-send blocked by sensitive word safety rule: {', '.join(matched)}"
                )

    subject = format_reply_subject(email_msg.subject)

    # Detect provider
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
        from app.email.smtp_imap_service import send_smtp_message
        send_smtp_message(
            account=account,
            to_email=email_msg.sender,
            subject=subject,
            body=reply_body,
            in_reply_to=email_msg.gmail_message_id,
            references=email_msg.gmail_message_id,
        )
    else:
        # Gmail OAuth API
        from app.email.gmail_service import _build_gmail_service, _send_reply
        service, _ = _build_gmail_service(account)
        await _send_reply(service, email_msg, reply_body, account.email_address)

    now = datetime.now(timezone.utc)

    # 1. Update the incoming message
    email_msg.status = EmailMessageStatus.sent
    email_msg.sent_at = now
    email_msg.draft_reply = reply_body
    if is_auto:
        email_msg.auto_sent = True

    # 2. Save outgoing message record (Save every email in and out, linked via related_message_id)
    outgoing_msg = EmailMessage(
        business_id=account.business_id,
        email_account_id=account.id,
        gmail_message_id=f"out-{uuid.uuid4().hex[:12]}",
        gmail_thread_id=email_msg.gmail_thread_id,
        related_message_id=email_msg.id,
        direction=EmailMessageDirection.outgoing,
        subject=subject,
        sender=account.email_address,
        recipient=email_msg.sender,
        body_text=reply_body,
        confidence_score=email_msg.confidence_score,
        auto_sent=bool(is_auto),
        status=EmailMessageStatus.sent,
        sent_at=now,
        received_at=now,
    )
    db.add(outgoing_msg)

    # If this was tied to a pending question, mark it resolved
    if email_msg.pending_question_id:
        pq_res = await db.execute(
            select(PendingQuestion).where(PendingQuestion.id == email_msg.pending_question_id)
        )
        pq = pq_res.scalar_one_or_none()
        if pq:
            pq.status = PendingQuestionStatus.resolved
            pq.owner_answer = reply_body
            pq.resolved_at = now

    return email_msg
