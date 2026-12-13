"""
Unified email processing pipeline for Support Brain.
Handles AI draft generation from Knowledge Brain + Lessons, Review vs. Auto mode,
email threading, duplicate prevention, and full bidirectional audit logging.
"""
from typing import List, Optional, Dict, Any
from uuid import UUID
import asyncio
import time
import uuid
from datetime import datetime, timezone
import json
import logging

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.models.models import (
    EmailAccount, EmailMessage, EmailMessageDirection,
    EmailMessageStatus, EmailProcessingMode, PendingQuestion,
    PendingQuestionSource, PendingQuestionStatus, Business, Lesson,
    EmailProcessingLog
)
from app.ai.gemini_client import generate_email_reply, compute_confidence_score_100, get_embedding
from app.ai.search import search_knowledge, search_lessons
from app.services.safety_service import detect_sensitive_words
from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

# Maximum AI processing time for incoming emails before routing to Needs Owner queue
EMAIL_AI_TIMEOUT_SECONDS: float = 20.0

DUPLICATE_REPLY_ERROR = (
    "This reply has already been sent. "
    "This email has already been replied to — duplicate sending is not allowed."
)


def _build_draft_sources(
    knowledge_results: List[dict],
    lessons: List[dict],
    used_lesson: bool,
    draft: str,
    fallback_reply: str,
) -> List[Dict[str, Any]]:
    """
    Build deduplicated, grounded list of knowledge-base sources used for an AI email draft.
    Returns [] if no sources were retrieved or if the draft fell back to the generic reply.
    """
    if not draft or draft.strip() == fallback_reply:
        return []

    sources: List[Dict[str, Any]] = []
    seen_keys = set()

    if used_lesson and lessons:
        best_lesson = lessons[0]
        lesson_id = str(best_lesson.get("lesson_id") or best_lesson.get("id") or "")
        q_text = (best_lesson.get("question") or "").strip()
        lesson_title = f"Verified Lesson: {q_text[:80]}" if q_text else "Verified Lesson"
        key = ("lesson", lesson_id or lesson_title.lower())
        seen_keys.add(key)
        sources.append({
            "source_id": lesson_id or None,
            "title": lesson_title,
            "source_type": "lesson",
            "file_name": None,
            "source_url": None,
        })

    for item in knowledge_results or []:
        source_id = str(item["source_id"]) if item.get("source_id") is not None else None
        raw_type = item.get("source_type")
        if raw_type and "." in str(raw_type):
            raw_type = str(raw_type).split(".")[-1].lower()
        elif raw_type:
            raw_type = str(raw_type).lower()
        file_name = (item.get("file_name") or "").strip() or None
        source_url = (item.get("source_url") or "").strip() or None
        raw_title = (item.get("source_title") or "").strip()

        # Prefer exact PDF filename when available; otherwise use source title or URL
        if raw_type == "pdf" and file_name:
            display_title = file_name
        elif raw_title:
            display_title = raw_title
        elif file_name:
            display_title = file_name
        elif source_url:
            display_title = source_url
        else:
            continue

        dedup_key = (source_id or display_title.lower(), raw_type or "")
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        sources.append({
            "source_id": source_id,
            "title": display_title,
            "source_type": raw_type,
            "file_name": file_name,
            "source_url": source_url,
        })

    return sources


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
    simulate_ai_outcome: Optional[str] = None,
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

        # Helper to route to Pending / Needs Owner queue without creating duplicates
        async def _route_to_pending(
            reason: str,
            flagged_words: Optional[List[str]] = None,
            confidence_val: Optional[int] = None,
        ):
            if email_msg.pending_question_id:
                return
            existing_pq_res = await db.execute(
                select(PendingQuestion).where(
                    PendingQuestion.business_id == business.id,
                    PendingQuestion.email_message_id == email_msg.id,
                )
            )
            existing_pq = existing_pq_res.scalars().first()
            if existing_pq:
                email_msg.pending_question_id = existing_pq.id
                return
            pending = PendingQuestion(
                business_id=business.id,
                source=PendingQuestionSource.email,
                email_message_id=email_msg.id,
                customer_question=body[:1000],
                customer_name=email_msg.sender,
                customer_email=email_msg.sender,
                confidence_score=confidence_val,
                flagged_sensitive_words=json.dumps(flagged_words) if flagged_words else None,
                routing_reason=reason,
            )
            db.add(pending)
            await db.flush()
            email_msg.pending_question_id = pending.id

        # 1-3. Run AI retrieval + draft generation with strict 20-second timeout & failure handling.
        # Wrap only AI thread calls in asyncio.wait_for (never cancel live SQLAlchemy DB queries mid-flight)
        # while enforcing the full EMAIL_AI_TIMEOUT_SECONDS wall-clock budget.
        fallback_reply = "Thank you for reaching out. Our team will review your inquiry and respond shortly."

        async def _run_ai_draft_pipeline():
            if simulate_ai_outcome == "timeout":
                await asyncio.wait_for(asyncio.sleep(1.0), timeout=0.05)
            elif simulate_ai_outcome == "failure":
                raise RuntimeError("Simulated AI provider unavailability")

            deadline = time.monotonic() + EMAIL_AI_TIMEOUT_SECONDS

            def _remaining() -> float:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise asyncio.TimeoutError("AI processing exceeded maximum time limit")
                return rem

            # Step A: Compute query embedding once with remaining timeout budget
            query_embedding = await asyncio.wait_for(
                asyncio.to_thread(get_embedding, body[:1000], "RETRIEVAL_QUERY"),
                timeout=_remaining(),
            )

            # Step B: Retrieve business-isolated lessons & knowledge chunks (never cancelled mid-SQL)
            lessons_res = await search_lessons(db, business.id, body[:1000], query_embedding=query_embedding)
            _remaining()
            kb_res = await search_knowledge(db, business.id, body[:1000], query_embedding=query_embedding)
            _remaining()

            lesson_ans = None
            lesson_sim = None
            if lessons_res:
                lesson_ans = lessons_res[0]["corrected_answer"]
                lesson_sim = lessons_res[0].get("similarity", 0.95)

            kb_chunks = [r["content"] for r in kb_res]

            used_lesson = False
            if lesson_ans:
                used_lesson = True
                draft_text = f"Thank you for contacting {business.name}.\n\n{lesson_ans}\n\nBest regards,\n{business.name} Support Team"
                conf_pct = compute_confidence_score_100(
                    question=body,
                    answer=draft_text,
                    lesson_similarity=lesson_sim,
                )
            elif kb_chunks:
                draft_text = await asyncio.wait_for(
                    asyncio.to_thread(
                        generate_email_reply,
                        customer_email_body=body,
                        subject=email_msg.subject or "",
                        knowledge_chunks=kb_chunks,
                        business_name=business.name,
                    ),
                    timeout=_remaining(),
                )
                if not draft_text or not str(draft_text).strip():
                    raise RuntimeError("AI provider returned an empty response")
                conf_pct = compute_confidence_score_100(
                    question=body,
                    answer=draft_text,
                    knowledge_results=kb_res,
                )
                if draft_text.strip() == fallback_reply:
                    conf_pct = 0
            else:
                draft_text = fallback_reply
                conf_pct = 0

            sources_used = _build_draft_sources(
                knowledge_results=kb_res,
                lessons=lessons_res,
                used_lesson=used_lesson,
                draft=draft_text,
                fallback_reply=fallback_reply,
            )
            return draft_text, conf_pct, sources_used

        try:
            draft, confidence_pct, draft_sources = await _run_ai_draft_pipeline()
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning(
                f"AI email processing timed out after {EMAIL_AI_TIMEOUT_SECONDS}s for email {email_msg.id}; "
                f"routing to Needs Owner queue without auto-sending."
            )
            email_msg.status = EmailMessageStatus.needs_owner
            email_msg.auto_sent = False
            email_msg.draft_reply = None
            email_msg.draft_sources = "[]"
            email_msg.confidence_score = None
            email_msg.ai_error_reason = (
                f"AI took longer than {int(EMAIL_AI_TIMEOUT_SECONDS)} seconds — marked as Needs owner for your manual review."
            )
            await _route_to_pending(reason="ai_timeout", flagged_words=matched_sensitive or None, confidence_val=None)
            db.add(EmailProcessingLog(
                business_id=business.id,
                email_account_id=account.id,
                gmail_message_id=email_msg.gmail_message_id,
                action="ai_timeout",
                status="needs_owner",
                details=f"AI processing exceeded {EMAIL_AI_TIMEOUT_SECONDS}s timeout; routed to Needs owner queue",
            ))
            continue
        except Exception as ai_err:
            logger.error(
                f"AI email processing failed for email {email_msg.id} ({type(ai_err).__name__}: {str(ai_err)[:200]}); "
                f"routing to Needs Owner queue without auto-sending."
            )
            email_msg.status = EmailMessageStatus.needs_owner
            email_msg.auto_sent = False
            email_msg.draft_reply = None
            email_msg.draft_sources = "[]"
            email_msg.confidence_score = None
            email_msg.ai_error_reason = (
                "AI could not generate a draft — marked as Needs owner for your manual review."
            )
            await _route_to_pending(reason="ai_failure", flagged_words=matched_sensitive or None, confidence_val=None)
            db.add(EmailProcessingLog(
                business_id=business.id,
                email_account_id=account.id,
                gmail_message_id=email_msg.gmail_message_id,
                action="ai_failure",
                status="needs_owner",
                details=f"AI provider error ({type(ai_err).__name__}); routed to Needs owner queue",
            ))
            continue

        email_msg.draft_reply = draft
        email_msg.draft_sources = json.dumps(draft_sources)
        email_msg.confidence_score = confidence_pct
        email_msg.ai_error_reason = None

        # 4. Enforce Safety Rule Priority (Sensitive Words ALWAYS override confidence threshold & Auto Mode)
        if matched_sensitive:
            email_msg.status = EmailMessageStatus.draft
            email_msg.auto_sent = False
            await _route_to_pending(reason="sensitive_word", flagged_words=matched_sensitive, confidence_val=confidence_pct)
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
                    await _route_to_pending(reason="auto_send_failed", confidence_val=confidence_pct)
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
                await _route_to_pending(reason="low_confidence", confidence_val=confidence_pct)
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
        raise ValueError(DUPLICATE_REPLY_ERROR)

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
