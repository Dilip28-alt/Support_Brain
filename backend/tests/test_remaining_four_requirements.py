"""
Automated tests for the 4 Remaining Requirements:
  1. Duplicate Email Send Prevention (backend lock, unique index, concurrent safety, thread preservation)
  2. Chat Rate Limiting — Maximum 10 Questions per rolling 60s window & exact polite message
  3. Knowledge Sources Used in Email Drafts (storage, API display, empty fallback, business isolation)
  4. AI Failure or >20s Timeout — Needs Owner Queue (Review & Auto modes, no auto-send, manual recovery, isolation)

Uses isolated test data and mocked email/AI providers (never modifies production data or sends real emails).
"""
import asyncio
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.email import email_processing
from app.email.email_processing import (
    EMAIL_AI_TIMEOUT_SECONDS,
    process_incoming_emails,
)
from app.main import app
from app.models.models import (
    Business,
    EmailAccount,
    EmailAccountStatus,
    EmailMessage,
    EmailMessageDirection,
    EmailMessageStatus,
    EmailProcessingMode,
    KnowledgeChunk,
    KnowledgeSource,
    KnowledgeSourceType,
    PendingQuestion,
    PendingQuestionStatus,
    User,
)
from app.services.rate_limit_service import (
    FRIENDLY_RATE_LIMIT_MESSAGE,
    check_and_record_chat_rate_limit,
)
from app.utils.auth import create_access_token, hash_password
from app.utils.encryption import encrypt_token


async def _create_test_tenant(session, prefix: str, mode: EmailProcessingMode = EmailProcessingMode.review):
    uid = uuid.uuid4().hex[:6]
    biz = Business(
        name=f"{prefix} Biz {uid}",
        slug=f"{prefix.lower()}-{uid}",
        widget_token=f"tok_{prefix.lower()}_{uid}",
        confidence_threshold=70,
        is_active=True,
    )
    session.add(biz)
    await session.flush()

    user = User(
        business_id=biz.id,
        email=f"{prefix.lower()}_{uid}@test.local",
        full_name=f"{prefix} Owner",
        hashed_password=hash_password("Pass123!"),
        is_owner=True,
        is_active=True,
    )
    acc = EmailAccount(
        business_id=biz.id,
        email_address=f"support@{biz.slug}.local",
        encrypted_access_token=encrypt_token("mock-access-token"),
        encrypted_refresh_token=encrypt_token("mock-refresh-token"),
        token_expiry=datetime.now(timezone.utc) + timedelta(hours=1),
        processing_mode=mode,
        status=EmailAccountStatus.connected,
    )
    session.add_all([user, acc])
    await session.flush()
    return biz, user, acc


# ─────────────────────────────────────────────────────────────────────────────
# Requirement 1: Duplicate Email Send Prevention
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_requirement_1_duplicate_email_send_prevention_and_concurrency():
    uid = uuid.uuid4().hex[:6]
    async with AsyncSessionLocal() as session:
        biz_a, user_a, acc_a = await _create_test_tenant(session, "Req1A", EmailProcessingMode.review)
        biz_b, user_b, _ = await _create_test_tenant(session, "Req1B", EmailProcessingMode.review)

        thread_1 = f"thread_r1_{uid}_1"
        thread_2 = f"thread_r1_{uid}_2"
        in_msg_1 = EmailMessage(
            business_id=biz_a.id,
            email_account_id=acc_a.id,
            gmail_message_id=f"gm_r1_{uid}_1",
            gmail_thread_id=thread_1,
            direction=EmailMessageDirection.incoming,
            subject="Warranty inquiry",
            sender="customer1@example.com",
            recipient=acc_a.email_address,
            body_text="What is the warranty period?",
            draft_reply="All laptops carry a 1-year warranty.",
            status=EmailMessageStatus.draft,
            received_at=datetime.now(timezone.utc),
        )
        in_msg_2 = EmailMessage(
            business_id=biz_a.id,
            email_account_id=acc_a.id,
            gmail_message_id=f"gm_r1_{uid}_2",
            gmail_thread_id=thread_2,
            direction=EmailMessageDirection.incoming,
            subject="Concurrent test",
            sender="customer2@example.com",
            recipient=acc_a.email_address,
            body_text="When do you open?",
            draft_reply="We open at 9 AM.",
            status=EmailMessageStatus.draft,
            received_at=datetime.now(timezone.utc),
        )
        session.add_all([in_msg_1, in_msg_2])
        await session.commit()
        biz_a_id, user_a_id, user_b_id = biz_a.id, user_a.id, user_b.id
        msg1_id, msg2_id = in_msg_1.id, in_msg_2.id

    headers_a = {"Authorization": f"Bearer {create_access_token({'sub': str(user_a_id)})}"}
    headers_b = {"Authorization": f"Bearer {create_access_token({'sub': str(user_b_id)})}"}

    mock_send_reply = mock.AsyncMock(return_value=None)
    mock_build_gmail = mock.MagicMock(return_value=(mock.MagicMock(), None))

    with (
        mock.patch("app.email.gmail_service._build_gmail_service", mock_build_gmail),
        mock.patch("app.email.gmail_service._send_reply", mock_send_reply),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Cross-tenant isolation: Business B cannot send Business A's email
            res_cross = await client.post(
                "/api/email/messages/send",
                json={"email_message_id": str(msg1_id), "reply_body": "Hijack attempt"},
                headers=headers_b,
            )
            assert res_cross.status_code == 400
            assert mock_send_reply.call_count == 0

            # 1st send succeeds
            res_1 = await client.post(
                "/api/email/messages/send",
                json={"email_message_id": str(msg1_id), "reply_body": "All laptops carry a 1-year warranty."},
                headers=headers_a,
            )
            assert res_1.status_code == 200, res_1.text
            assert res_1.json()["status"] == "sent"
            assert res_1.json()["gmail_thread_id"] == thread_1
            assert mock_send_reply.call_count == 1

            # 2nd send MUST be rejected with exact duplicate message
            res_2 = await client.post(
                "/api/email/messages/send",
                json={"email_message_id": str(msg1_id), "reply_body": "All laptops carry a 1-year warranty."},
                headers=headers_a,
            )
            assert res_2.status_code == 400
            assert res_2.json()["detail"] == "Duplicate send prevented! This reply has already been sent."
            assert mock_send_reply.call_count == 1  # Never dispatched twice!

            # 3rd repeated click also safely rejected with exact message
            res_3 = await client.post(
                "/api/email/messages/send",
                json={"email_message_id": str(msg1_id), "reply_body": "All laptops carry a 1-year warranty."},
                headers=headers_a,
            )
            assert res_3.status_code == 400
            assert res_3.json()["detail"] == "Duplicate send prevented! This reply has already been sent."
            assert mock_send_reply.call_count == 1

            # Simultaneous double-click concurrency test on msg2
            c1, c2 = await asyncio.gather(
                client.post(
                    "/api/email/messages/send",
                    json={"email_message_id": str(msg2_id), "reply_body": "We open at 9 AM."},
                    headers=headers_a,
                ),
                client.post(
                    "/api/email/messages/send",
                    json={"email_message_id": str(msg2_id), "reply_body": "We open at 9 AM."},
                    headers=headers_a,
                ),
            )
            statuses = sorted([c1.status_code, c2.status_code])
            assert statuses == [200, 400], f"Expected [200, 400], got {statuses}"

    # Verify DB has strictly ONE outgoing email per incoming message and preserves thread IDs
    async with AsyncSessionLocal() as session:
        out_1 = (await session.execute(
            select(EmailMessage).where(
                EmailMessage.business_id == biz_a_id,
                EmailMessage.related_message_id == msg1_id,
                EmailMessage.direction == EmailMessageDirection.outgoing,
            )
        )).scalars().all()
        assert len(out_1) == 1
        assert out_1[0].gmail_thread_id == thread_1

        out_2 = (await session.execute(
            select(EmailMessage).where(
                EmailMessage.business_id == biz_a_id,
                EmailMessage.related_message_id == msg2_id,
                EmailMessage.direction == EmailMessageDirection.outgoing,
            )
        )).scalars().all()
        assert len(out_2) == 1
        assert out_2[0].gmail_thread_id == thread_2


# ─────────────────────────────────────────────────────────────────────────────
# Requirement 2: Chat Rate Limiting — Maximum 10 Questions / Rolling 60s
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_requirement_2_chat_rate_limit_10_questions_and_exact_message():
    assert FRIENDLY_RATE_LIMIT_MESSAGE == (
        "You've reached the question limit. Please wait a moment before asking again."
    )

    uid = uuid.uuid4().hex[:6]
    async with AsyncSessionLocal() as session:
        biz_a, _, _ = await _create_test_tenant(session, "Req2A")
        biz_b, _, _ = await _create_test_tenant(session, "Req2B")
        await session.commit()
        biz_a_id, tok_a, tok_b = biz_a.id, biz_a.widget_token, biz_b.widget_token

    visitor_1 = f"req2_visitor_one_{uid}_12345"
    visitor_2 = f"req2_visitor_two_{uid}_67890"

    fake_chat_resp = {
        "conversation_id": uuid.uuid4(),
        "message_id": uuid.uuid4(),
        "answer": "Fast mocked answer",
        "source_chunks": [],
        "lesson_used": None,
        "confidence_score": 88,
        "confidence_note": "Estimated confidence indicator based on knowledge grounding",
        "is_pending": False,
    }
    mock_handle_chat = mock.AsyncMock(return_value=fake_chat_resp)

    with mock.patch("app.routes.chat.handle_chat", mock_handle_chat):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # Questions 1-10 succeed
            for i in range(10):
                r = await client.post(
                    "/api/chat",
                    json={"business_token": tok_a, "question": f"Q{i+1}"},
                    headers={"X-Visitor-Id": visitor_1},
                )
                assert r.status_code == 200, f"Question {i+1} failed: {r.text}"

            assert mock_handle_chat.call_count == 10

            # Question 11 rejected with 429 and exact required message
            r11 = await client.post(
                "/api/chat",
                json={"business_token": tok_a, "question": "Q11 blocked"},
                headers={"X-Visitor-Id": visitor_1},
            )
            assert r11.status_code == 429
            assert r11.json()["detail"] == "You've reached the question limit. Please wait a moment before asking again."
            assert mock_handle_chat.call_count == 10  # 11th NOT processed

            # Different visitor NOT blocked
            r_other_visitor = await client.post(
                "/api/chat",
                json={"business_token": tok_a, "question": "Visitor 2 Q1"},
                headers={"X-Visitor-Id": visitor_2},
            )
            assert r_other_visitor.status_code == 200

            # Different business NOT blocked for Visitor 1
            r_other_biz = await client.post(
                "/api/chat",
                json={"business_token": tok_b, "question": "Biz B Q1"},
                headers={"X-Visitor-Id": visitor_1},
            )
            assert r_other_biz.status_code == 200

    # Window recovery after 60 seconds
    async with AsyncSessionLocal() as session:
        t0 = datetime.now(timezone.utc)
        vk = f"req2_window_{uid}"
        for i in range(10):
            ok, _ = await check_and_record_chat_rate_limit(session, biz_a_id, vk, now_utc=t0 + timedelta(seconds=i))
            assert ok is True
        ok_11, _ = await check_and_record_chat_rate_limit(session, biz_a_id, vk, now_utc=t0 + timedelta(seconds=25))
        assert ok_11 is False
        ok_after, _ = await check_and_record_chat_rate_limit(session, biz_a_id, vk, now_utc=t0 + timedelta(seconds=61))
        assert ok_after is True


# ─────────────────────────────────────────────────────────────────────────────
# Requirement 3: Show Knowledge Sources Used in Email Drafts
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_requirement_3_email_draft_knowledge_sources_and_isolation():
    uid = uuid.uuid4().hex[:6]
    async with AsyncSessionLocal() as session:
        biz_a, user_a, acc_a = await _create_test_tenant(session, "Req3A", EmailProcessingMode.review)
        biz_b, _, _ = await _create_test_tenant(session, "Req3B", EmailProcessingMode.review)

        # Business A sources: PDF + Website
        ks_pdf = KnowledgeSource(
            business_id=biz_a.id,
            source_type=KnowledgeSourceType.pdf,
            title="Laptop Repair Pricing",
            file_name="Laptop_Repair_Pricing.pdf",
            is_processed=True,
            chunk_count=1,
        )
        ks_url = KnowledgeSource(
            business_id=biz_a.id,
            source_type=KnowledgeSourceType.url,
            title="Laptop_Repair_Website",
            source_url="https://repairs.example.com/screens",
            is_processed=True,
            chunk_count=1,
        )
        # Business B source with similar keywords — MUST NEVER appear in Business A's draft_sources!
        ks_b = KnowledgeSource(
            business_id=biz_b.id,
            source_type=KnowledgeSourceType.pdf,
            title="Secret Biz B Pricing",
            file_name="Secret_BizB_Pricing.pdf",
            is_processed=True,
            chunk_count=1,
        )
        session.add_all([ks_pdf, ks_url, ks_b])
        await session.flush()

        session.add_all([
            KnowledgeChunk(
                business_id=biz_a.id,
                source_id=ks_pdf.id,
                chunk_index=0,
                content="Laptop screen replacement cost starts at ₹2,000 including diagnostics.",
                embedding=None,
            ),
            KnowledgeChunk(
                business_id=biz_a.id,
                source_id=ks_url.id,
                chunk_index=0,
                content="Laptop screen replacement turnaround time is 2 hours at our repair center.",
                embedding=None,
            ),
            KnowledgeChunk(
                business_id=biz_b.id,
                source_id=ks_b.id,
                chunk_index=0,
                content="Laptop screen replacement cost at Business B is ₹9,999.",
                embedding=None,
            ),
        ])

        matched_email = EmailMessage(
            business_id=biz_a.id,
            email_account_id=acc_a.id,
            gmail_message_id=f"gm_r3_match_{uid}",
            gmail_thread_id=f"thread_r3_match_{uid}",
            direction=EmailMessageDirection.incoming,
            subject="Laptop screen replacement",
            sender="buyer@example.com",
            recipient=acc_a.email_address,
            body_text="What is the laptop screen replacement cost?",
            status=EmailMessageStatus.pending,
            received_at=datetime.now(timezone.utc),
        )
        unmatched_email = EmailMessage(
            business_id=biz_a.id,
            email_account_id=acc_a.id,
            gmail_message_id=f"gm_r3_none_{uid}",
            gmail_thread_id=f"thread_r3_none_{uid}",
            direction=EmailMessageDirection.incoming,
            subject="Submarine parts",
            sender="curious@example.com",
            recipient=acc_a.email_address,
            body_text="Do you sell nuclear submarine propellers?",
            status=EmailMessageStatus.pending,
            received_at=datetime.now(timezone.utc),
        )
        session.add_all([matched_email, unmatched_email])
        await session.flush()

        # Use deterministic lexical fallback (get_embedding -> None) + mocked reply generator
        with (
            mock.patch("app.email.email_processing.get_embedding", return_value=None),
            mock.patch(
                "app.email.email_processing.generate_email_reply",
                return_value="Laptop screen replacement starts at ₹2,000.",
            ),
        ):
            await process_incoming_emails(session, [matched_email, unmatched_email], biz_a, acc_a)
        await session.commit()
        user_a_id = user_a.id
        matched_id, unmatched_id = str(matched_email.id), str(unmatched_email.id)

    headers_a = {"Authorization": f"Bearer {create_access_token({'sub': str(user_a_id)})}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res = await client.get("/api/email/messages", headers=headers_a)
        assert res.status_code == 200
        by_id = {m["id"]: m for m in res.json()}

        # Matched email draft displays both real Business A sources and ZERO Business B sources
        m_matched = by_id[matched_id]
        assert m_matched["status"] == "draft"
        assert "₹2,000" in m_matched["draft_reply"]
        titles = [s["title"] for s in m_matched["draft_sources"]]
        assert "Laptop_Repair_Pricing.pdf" in titles
        assert "Laptop_Repair_Website" in titles
        assert "Secret_BizB_Pricing.pdf" not in titles

        # Unmatched email has empty draft_sources (UI renders "No knowledge sources found.")
        m_unmatched = by_id[unmatched_id]
        assert m_unmatched["draft_sources"] == []


# ─────────────────────────────────────────────────────────────────────────────
# Requirement 4: AI Failure or >20s Timeout — Needs Owner Queue
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_requirement_4_ai_timeout_and_provider_failure_needs_owner_queue():
    # Confirm production timeout constant is strictly 20 seconds
    assert EMAIL_AI_TIMEOUT_SECONDS == 20.0

    uid = uuid.uuid4().hex[:6]
    async with AsyncSessionLocal() as session:
        biz_a, user_a, acc_auto = await _create_test_tenant(session, "Req4A", EmailProcessingMode.auto)
        biz_b, user_b, _ = await _create_test_tenant(session, "Req4B", EmailProcessingMode.review)

        # Seed a matching chunk so generate_email_reply is invoked
        ks = KnowledgeSource(
            business_id=biz_a.id,
            source_type=KnowledgeSourceType.text,
            title="Repair FAQ",
            is_processed=True,
            chunk_count=1,
        )
        session.add(ks)
        await session.flush()
        session.add(KnowledgeChunk(
            business_id=biz_a.id,
            source_id=ks.id,
            chunk_index=0,
            content="Battery replacement service is available Monday through Saturday.",
            embedding=None,
        ))

        timeout_email = EmailMessage(
            business_id=biz_a.id,
            email_account_id=acc_auto.id,
            gmail_message_id=f"gm_r4_to_{uid}",
            gmail_thread_id=f"thread_r4_to_{uid}",
            direction=EmailMessageDirection.incoming,
            subject="Battery replacement timing",
            sender="slowcase@example.com",
            recipient=acc_auto.email_address,
            body_text="When is battery replacement service available?",
            status=EmailMessageStatus.pending,
            received_at=datetime.now(timezone.utc),
        )
        failure_auto_email = EmailMessage(
            business_id=biz_a.id,
            email_account_id=acc_auto.id,
            gmail_message_id=f"gm_r4_fail_auto_{uid}",
            gmail_thread_id=f"thread_r4_fail_auto_{uid}",
            direction=EmailMessageDirection.incoming,
            subject="Battery replacement pricing",
            sender="failauto@example.com",
            recipient=acc_auto.email_address,
            body_text="Tell me about battery replacement service.",
            status=EmailMessageStatus.pending,
            received_at=datetime.now(timezone.utc),
        )
        failure_review_email = EmailMessage(
            business_id=biz_a.id,
            email_account_id=acc_auto.id,
            gmail_message_id=f"gm_r4_fail_rev_{uid}",
            gmail_thread_id=f"thread_r4_fail_rev_{uid}",
            direction=EmailMessageDirection.incoming,
            subject="Battery replacement review mode",
            sender="failrev@example.com",
            recipient=acc_auto.email_address,
            body_text="Is battery replacement available on Saturday?",
            status=EmailMessageStatus.pending,
            received_at=datetime.now(timezone.utc),
        )
        session.add_all([timeout_email, failure_auto_email, failure_review_email])
        await session.flush()

        mock_dispatch = mock.AsyncMock()

        def _slow_ai(*args, **kwargs):
            time.sleep(3.5)
            return "Should never return in time"

        # 1. Simulate AI timeout in Auto Mode (patch timeout to 2.5s so DB search finishes & AI generation times out)
        with (
            mock.patch.object(email_processing, "EMAIL_AI_TIMEOUT_SECONDS", 2.5),
            mock.patch("app.email.email_processing.get_embedding", return_value=None),
            mock.patch("app.email.email_processing.generate_email_reply", side_effect=_slow_ai),
            mock.patch("app.email.email_processing.dispatch_email_reply", mock_dispatch),
        ):
            await process_incoming_emails(session, [timeout_email], biz_a, acc_auto)
            # Re-run on same email to prove NO duplicate PendingQuestion is created
            await process_incoming_emails(session, [timeout_email], biz_a, acc_auto)

        # 2. Simulate AI provider failure in Auto Mode
        with (
            mock.patch("app.email.email_processing.get_embedding", return_value=None),
            mock.patch(
                "app.email.email_processing.generate_email_reply",
                side_effect=RuntimeError("Upstream AI provider 503 outage"),
            ),
            mock.patch("app.email.email_processing.dispatch_email_reply", mock_dispatch),
        ):
            await process_incoming_emails(session, [failure_auto_email], biz_a, acc_auto)

        # 3. Simulate AI provider failure in Review Mode
        acc_auto.processing_mode = EmailProcessingMode.review
        with (
            mock.patch("app.email.email_processing.get_embedding", return_value=None),
            mock.patch(
                "app.email.email_processing.generate_email_reply",
                side_effect=RuntimeError("Upstream AI provider error"),
            ),
            mock.patch("app.email.email_processing.dispatch_email_reply", mock_dispatch),
        ):
            await process_incoming_emails(session, [failure_review_email], biz_a, acc_auto)

        await session.commit()

        # Verify ZERO automatic replies were dispatched
        assert mock_dispatch.call_count == 0

        biz_a_id, user_a_id, user_b_id = biz_a.id, user_a.id, user_b.id
        to_id = timeout_email.id
        fa_id = failure_auto_email.id
        fr_id = failure_review_email.id

    # Verify DB state: all 3 emails preserved as needs_owner, 0 outgoing emails, exactly 1 PendingQuestion each
    async with AsyncSessionLocal() as session:
        outgoing = (await session.execute(
            select(EmailMessage).where(
                EmailMessage.business_id == biz_a_id,
                EmailMessage.direction == EmailMessageDirection.outgoing,
            )
        )).scalars().all()
        assert len(outgoing) == 0

        pqs_timeout = (await session.execute(
            select(PendingQuestion).where(
                PendingQuestion.business_id == biz_a_id,
                PendingQuestion.email_message_id == to_id,
            )
        )).scalars().all()
        assert len(pqs_timeout) == 1  # No duplicates even when reprocessed!
        assert pqs_timeout[0].routing_reason == "ai_timeout"

        pqs_fail = (await session.execute(
            select(PendingQuestion).where(
                PendingQuestion.business_id == biz_a_id,
                PendingQuestion.email_message_id.in_([fa_id, fr_id]),
            )
        )).scalars().all()
        assert len(pqs_fail) == 2
        assert all(p.routing_reason == "ai_failure" for p in pqs_fail)

    # Verify API Needs Owner filter, business isolation, and manual owner response recovery
    headers_a = {"Authorization": f"Bearer {create_access_token({'sub': str(user_a_id)})}"}
    headers_b = {"Authorization": f"Bearer {create_access_token({'sub': str(user_b_id)})}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res_a = await client.get("/api/email/messages?status_filter=needs_owner", headers=headers_a)
        assert res_a.status_code == 200
        ids_a = {m["id"] for m in res_a.json()}
        assert {str(to_id), str(fa_id), str(fr_id)}.issubset(ids_a)
        for m in res_a.json():
            assert m["status"] == "needs_owner"
            assert m["auto_sent"] is False
            assert m["ai_error_reason"]

        # Business B sees ZERO of Business A's Needs Owner emails
        res_b = await client.get("/api/email/messages?status_filter=needs_owner", headers=headers_b)
        assert res_b.status_code == 200
        assert len(res_b.json()) == 0

        # Owner manually opens & responds to the timed-out email
        mock_send = mock.AsyncMock(return_value=None)
        mock_gmail = mock.MagicMock(return_value=(mock.MagicMock(), None))
        with (
            mock.patch("app.email.gmail_service._build_gmail_service", mock_gmail),
            mock.patch("app.email.gmail_service._send_reply", mock_send),
        ):
            manual_res = await client.post(
                "/api/email/messages/send",
                json={
                    "email_message_id": str(to_id),
                    "reply_body": "Hi! Battery replacement is available Mon–Sat, 9 AM to 6 PM.",
                },
                headers=headers_a,
            )
            assert manual_res.status_code == 200, manual_res.text
            assert manual_res.json()["status"] == "sent"
            assert mock_send.call_count == 1

            # Duplicate send on manually replied Needs Owner email is also blocked
            dup_manual = await client.post(
                "/api/email/messages/send",
                json={
                    "email_message_id": str(to_id),
                    "reply_body": "Duplicate reply",
                },
                headers=headers_a,
            )
            assert dup_manual.status_code == 400
            assert dup_manual.json()["detail"] == "Duplicate send prevented! This reply has already been sent."

    # Confirm linked PendingQuestion was resolved after manual owner reply
    async with AsyncSessionLocal() as session:
        pq = (await session.execute(
            select(PendingQuestion).where(PendingQuestion.email_message_id == to_id)
        )).scalar_one()
        assert pq.status == PendingQuestionStatus.resolved


@pytest.mark.asyncio
async def test_simulate_incoming_ai_failure_and_timeout_returns_needs_owner_without_error():
    """
    End-to-end API test via /api/email/simulate-incoming:
    When AI fails or exceeds 20s, API returns HTTP 200 (no error), marks the email
    'needs_owner', shows it in the owner's list, and never sends an automatic reply.
    """
    async with AsyncSessionLocal() as session:
        _, user_a, _ = await _create_test_tenant(session, "SimNO", EmailProcessingMode.auto)
        await session.commit()
        user_a_id = user_a.id

    headers = {"Authorization": f"Bearer {create_access_token({'sub': str(user_a_id)})}"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r_fail = await client.post(
            "/api/email/simulate-incoming",
            json={
                "sender_name": "Sim User",
                "sender_email": "sim.fail@example.com",
                "subject": "AI failure live test",
                "body": "Please check my order status.",
                "simulate_ai_outcome": "failure",
            },
            headers=headers,
        )
        assert r_fail.status_code == 200, r_fail.text
        assert r_fail.json()["status"] == "needs_owner"
        assert r_fail.json()["auto_sent"] is False

        r_to = await client.post(
            "/api/email/simulate-incoming",
            json={
                "sender_name": "Sim User",
                "sender_email": "sim.timeout@example.com",
                "subject": "AI timeout live test",
                "body": "Please check warranty terms.",
                "simulate_ai_outcome": "timeout",
            },
            headers=headers,
        )
        assert r_to.status_code == 200, r_to.text
        assert r_to.json()["status"] == "needs_owner"
        assert r_to.json()["auto_sent"] is False

        # Both appear in owner's Needs owner list and Pending list
        owner_list = await client.get("/api/email/messages?status_filter=needs_owner", headers=headers)
        assert owner_list.status_code == 200
        ids = {m["id"] for m in owner_list.json()}
        assert r_fail.json()["id"] in ids
        assert r_to.json()["id"] in ids

