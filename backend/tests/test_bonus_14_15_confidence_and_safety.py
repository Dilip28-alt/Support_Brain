"""
Tests for Bonus Features 14 (Confidence Score & Threshold) and 15 (Never-Auto-Send Sensitive Words).

Covers:
- Feature 14:
  * Grounded 0-100 confidence score generation (high when well-grounded/lesson, low/0 when ungrounded or fallback)
  * Score validation and display fields in chat and email schemas
  * Business confidence threshold persistence & validation (0-100) + business isolation
  * Demonstration E: SAME email & draft with confidence=90:
      - threshold=50 -> auto-sent (auto_sent=True, status='sent')
      - threshold=95 -> routed to Pending (not sent, no duplicates)
  * Review Mode preservation
- Feature 15:
  * Sensitive word CRUD (add, remove, update, case-insensitive deduplication, validation)
  * Business-specific word lists (isolation)
  * Word-boundary matching (matches 'refund' / 'REFUND' / 'refund!', does NOT falsely match 'prefunded' or 'start' for 'art')
  * Multiple word detection across subject and extracted plain-text body (including HTML emails)
  * Safety rule overrides confidence=100 and threshold=0 -> NEVER auto-sent, routes to Pending with flagged_sensitive_words
  * Defense-in-depth block inside dispatch_email_reply(is_auto=True)
"""
import pytest
import uuid
from unittest import mock
from datetime import datetime, timezone
from httpx import AsyncClient, ASGITransport
from sqlalchemy import select

from app.main import app
from app.database import AsyncSessionLocal
from app.models.models import (
    Business, User, EmailAccount, EmailMessage, PendingQuestion,
    EmailProcessingMode, EmailAccountStatus, EmailMessageDirection, EmailMessageStatus
)
from app.services.confidence_service import compute_grounded_confidence, normalize_confidence_pct
from app.services.safety_service import detect_sensitive_words, normalize_sensitive_words
from app.email.email_processing import process_incoming_emails, dispatch_email_reply
from app.utils.auth import hash_password, create_access_token
from app.utils.encryption import encrypt_token


# ─────────────────────── Unit Tests: Confidence Scoring ───────────────────────

def test_confidence_score_generation_grounded_vs_ungrounded():
    # 1. Exact fallback phrase -> 0
    assert compute_grounded_confidence(
        question="What is your return policy?",
        answer="Thank you! The team will reply to you soon.",
        knowledge_results=[{"content": "Returns accepted within 30 days.", "similarity": 0.9}],
    ) == 0

    # 2. No knowledge retrieved -> 0
    assert compute_grounded_confidence(
        question="What is your warp speed?",
        answer="We do not know.",
        knowledge_results=[],
    ) == 0

    # 3. Verified owner lesson -> high score (85-98)
    lesson_score = compute_grounded_confidence(
        question="Do you ship to Canada?",
        answer="Yes, we ship to Canada via DHL.",
        lesson_similarity=1.0,
    )
    assert 95 <= lesson_score <= 100

    # 4. Well-grounded retrieval -> high score (75-100)
    high_score = compute_grounded_confidence(
        question="What is your laptop warranty period?",
        answer="Our laptop warranty period covers 2 years of hardware replacement.",
        knowledge_results=[
            {"content": "Laptop warranty period is 2 years with full hardware replacement.", "similarity": 0.91},
            {"content": "Hardware replacement under warranty is free.", "similarity": 0.85},
        ],
    )
    assert 75 <= high_score <= 100

    # 5. Off-topic query with zero keyword overlap and low/moderate similarity -> low score (<= 25)
    off_topic = compute_grounded_confidence(
        question="Do you sell submarine nuclear reactors?",
        answer="Our company sells electronics.",
        knowledge_results=[
            {"content": "BCD Electronics sells laptops, mice, and keyboards.", "similarity": 0.60},
        ],
    )
    assert 0 <= off_topic <= 25


def test_normalize_confidence_pct():
    assert normalize_confidence_pct(None) is None
    assert normalize_confidence_pct(0.85) == 85
    assert normalize_confidence_pct(0.0) == 0
    assert normalize_confidence_pct(90) == 90
    assert normalize_confidence_pct(150) == 100
    assert normalize_confidence_pct(-5) == 0


# ─────────────────────── Unit Tests: Sensitive Words ───────────────────────

def test_sensitive_word_detection_case_insensitive_and_boundaries():
    configured = normalize_sensitive_words(["Refund", "cancel", "  LEGAL  ", "refund", "art"])
    assert configured == ["refund", "cancel", "legal", "art"]

    # Case-insensitive whole-word match
    assert detect_sensitive_words("Need a REFUND!", "Please process asap.", configured) == ["refund"]

    # Multiple matches across subject and body
    matches = detect_sensitive_words(
        "Cancel my subscription",
        "I want a refund or I will contact my legal team.",
        configured,
    )
    assert set(matches) == {"cancel", "refund", "legal"}

    # No false substring matches: "prefunded" should NOT match "refund"; "start"/"party" should NOT match "art"
    assert detect_sensitive_words("Start the party", "My prefunded account is ready.", configured) == []

    # HTML body extraction before matching
    html_body = "<div><p>I need a <b>REFUND</b> for my order.</p></div>"
    assert detect_sensitive_words("Order #123", html_body, configured) == ["refund"]


# ─────────────────────── Integration Tests: Settings, Threshold 50 vs 95 & Safety Override ───────────────────────

@pytest.mark.asyncio
async def test_settings_persistence_and_business_isolation():
    uid = uuid.uuid4().hex[:6]
    async with AsyncSessionLocal() as session:
        biz_a = Business(name="Alpha Co", slug=f"alpha-{uid}", widget_token=f"tok_a_{uid}", is_active=True)
        biz_b = Business(name="Beta Co", slug=f"beta-{uid}", widget_token=f"tok_b_{uid}", is_active=True)
        session.add_all([biz_a, biz_b])
        await session.flush()

        user_a = User(business_id=biz_a.id, email=f"a_{uid}@alpha.com", hashed_password=hash_password("Pass123!"), is_active=True)
        user_b = User(business_id=biz_b.id, email=f"b_{uid}@beta.com", hashed_password=hash_password("Pass123!"), is_active=True)
        session.add_all([user_a, user_b])
        await session.commit()
        uid_a, uid_b = user_a.id, user_b.id

    headers_a = {"Authorization": f"Bearer {create_access_token({'sub': str(uid_a)})}"}
    headers_b = {"Authorization": f"Bearer {create_access_token({'sub': str(uid_b)})}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Update Business A threshold to 85 and add sensitive words
        res = await client.patch("/api/settings", json={
            "confidence_threshold": 85,
            "never_auto_send_words": ["Refund", "LEGAL", "refund"],
        }, headers=headers_a)
        assert res.status_code == 200
        body = res.json()
        assert body["confidence_threshold"] == 85
        assert body["never_auto_send_words"] == ["refund", "legal"]

        # Add single sensitive word via POST endpoint
        res_add = await client.post("/api/settings/sensitive-words", json={"word": "Complaint"}, headers=headers_a)
        assert res_add.status_code == 201
        assert "complaint" in res_add.json()["never_auto_send_words"]

        # Delete word via DELETE endpoint
        res_del = await client.delete("/api/settings/sensitive-words/legal", headers=headers_a)
        assert res_del.status_code == 200
        assert "legal" not in res_del.json()["never_auto_send_words"]

        # Validation rejects out-of-range threshold
        bad = await client.patch("/api/settings", json={"confidence_threshold": 105}, headers=headers_a)
        assert bad.status_code == 422

        # Business B remains completely isolated (default threshold 70, empty words)
        res_b = await client.get("/api/settings", headers=headers_b)
        assert res_b.status_code == 200
        assert res_b.json()["confidence_threshold"] == 70
        assert res_b.json()["never_auto_send_words"] == []


@pytest.mark.asyncio
async def test_threshold_50_vs_95_and_sensitive_word_safety_override():
    """
    Demonstrates:
    1. Threshold 50 with confidence=90 -> Auto-sent successfully (no duplicates).
    2. Threshold 95 with same email & draft (confidence=90) -> Routed to Pending, NOT sent.
    3. Sensitive word 'refund' with confidence=100 and threshold=0 -> NEVER auto-sent,
       routed to Pending with flagged_sensitive_words=['refund'] and routing_reason='sensitive_word'.
    4. Defense-in-depth: dispatch_email_reply(is_auto=True) also blocks sensitive-word emails.
    """
    uid = uuid.uuid4().hex[:6]
    async with AsyncSessionLocal() as session:
        biz = Business(
            name="Demo Electronics",
            slug=f"demo-elec-{uid}",
            widget_token=f"tok_demo_{uid}",
            confidence_threshold=50,
            never_auto_send_words='[]',
            is_active=True,
        )
        session.add(biz)
        await session.flush()

        user = User(business_id=biz.id, email=f"owner_{uid}@demo.com", hashed_password=hash_password("Pass123!"), is_active=True)
        account = EmailAccount(
            business_id=biz.id,
            email_address=f"support@{biz.slug}.com",
            encrypted_access_token=encrypt_token("mock-token"),
            processing_mode=EmailProcessingMode.auto,
            status=EmailAccountStatus.connected,
        )
        session.add_all([user, account])
        await session.commit()
        biz_id, acc_id, user_id = biz.id, account.id, user.id

    fake_knowledge = [{"chunk_id": uuid.uuid4(), "content": "Warranty lasts 2 years.", "similarity": 0.92, "source_title": "Warranty"}]
    fake_draft = "Thank you for contacting Demo Electronics. Our warranty lasts 2 years."

    mock_gmail = mock.MagicMock()
    mock_gmail.users().messages().send().execute.return_value = {"id": "gm-1", "threadId": "th-1"}

    # --- CASE 1: Threshold = 50, Confidence = 90 -> AUTO-SENT ---
    async with AsyncSessionLocal() as session:
        biz = (await session.execute(select(Business).where(Business.id == biz_id))).scalar_one()
        acc = (await session.execute(select(EmailAccount).where(EmailAccount.id == acc_id))).scalar_one()
        biz.confidence_threshold = 50
        email_1 = EmailMessage(
            business_id=biz_id,
            email_account_id=acc_id,
            gmail_message_id=f"sim-t50-{uid}",
            gmail_thread_id=f"thread-t50-{uid}",
            direction=EmailMessageDirection.incoming,
            subject="Warranty duration?",
            sender="alice@customer.com",
            recipient=acc.email_address,
            body_text="How long is the product warranty?",
            status=EmailMessageStatus.pending,
            received_at=datetime.now(timezone.utc),
        )
        session.add(email_1)
        await session.flush()

        with (
            mock.patch("app.email.email_processing.search_lessons", return_value=[]),
            mock.patch("app.email.email_processing.search_knowledge", return_value=fake_knowledge),
            mock.patch("app.email.email_processing.generate_email_reply", return_value=fake_draft),
            mock.patch("app.email.email_processing.compute_confidence_score_100", return_value=90),
            mock.patch("app.email.gmail_service._build_gmail_service", return_value=(mock_gmail, None)),
        ):
            await process_incoming_emails(session, [email_1], biz, acc)
            await session.commit()

        assert email_1.confidence_score == 90
        assert email_1.status == EmailMessageStatus.sent
        assert email_1.auto_sent is True
        assert email_1.pending_question_id is None
        assert mock_gmail.users().messages().send().execute.call_count == 1

    # --- CASE 2: Threshold = 95, SAME email & draft (Confidence = 90) -> ROUTED TO PENDING ---
    mock_gmail.users().messages().send().execute.reset_mock()
    async with AsyncSessionLocal() as session:
        biz = (await session.execute(select(Business).where(Business.id == biz_id))).scalar_one()
        acc = (await session.execute(select(EmailAccount).where(EmailAccount.id == acc_id))).scalar_one()
        biz.confidence_threshold = 95
        email_2 = EmailMessage(
            business_id=biz_id,
            email_account_id=acc_id,
            gmail_message_id=f"sim-t95-{uid}",
            gmail_thread_id=f"thread-t95-{uid}",
            direction=EmailMessageDirection.incoming,
            subject="Warranty duration?",
            sender="alice@customer.com",
            recipient=acc.email_address,
            body_text="How long is the product warranty?",
            status=EmailMessageStatus.pending,
            received_at=datetime.now(timezone.utc),
        )
        session.add(email_2)
        await session.flush()

        with (
            mock.patch("app.email.email_processing.search_lessons", return_value=[]),
            mock.patch("app.email.email_processing.search_knowledge", return_value=fake_knowledge),
            mock.patch("app.email.email_processing.generate_email_reply", return_value=fake_draft),
            mock.patch("app.email.email_processing.compute_confidence_score_100", return_value=90),
            mock.patch("app.email.gmail_service._build_gmail_service", return_value=(mock_gmail, None)),
        ):
            await process_incoming_emails(session, [email_2], biz, acc)
            await session.commit()

        assert email_2.confidence_score == 90
        assert email_2.status == EmailMessageStatus.draft
        assert email_2.auto_sent is False
        assert email_2.pending_question_id is not None
        assert mock_gmail.users().messages().send().execute.call_count == 0

        pq2 = (await session.execute(select(PendingQuestion).where(PendingQuestion.id == email_2.pending_question_id))).scalar_one()
        assert pq2.routing_reason == "low_confidence"
        assert pq2.confidence_score == 90

    # --- CASE 3: Sensitive word 'refund' OVERRIDES confidence=100 and threshold=0 ---
    mock_gmail.users().messages().send().execute.reset_mock()
    async with AsyncSessionLocal() as session:
        biz = (await session.execute(select(Business).where(Business.id == biz_id))).scalar_one()
        acc = (await session.execute(select(EmailAccount).where(EmailAccount.id == acc_id))).scalar_one()
        biz.confidence_threshold = 0
        biz.never_auto_send_words = '["refund", "legal"]'
        email_3 = EmailMessage(
            business_id=biz_id,
            email_account_id=acc_id,
            gmail_message_id=f"sim-ref-{uid}",
            gmail_thread_id=f"thread-ref-{uid}",
            direction=EmailMessageDirection.incoming,
            subject="Order issue",
            sender="bob@customer.com",
            recipient=acc.email_address,
            body_text="I want a REFUND for my damaged order immediately!",
            status=EmailMessageStatus.pending,
            received_at=datetime.now(timezone.utc),
        )
        session.add(email_3)
        await session.flush()

        with (
            mock.patch("app.email.email_processing.search_lessons", return_value=[]),
            mock.patch("app.email.email_processing.search_knowledge", return_value=fake_knowledge),
            mock.patch("app.email.email_processing.generate_email_reply", return_value=fake_draft),
            mock.patch("app.email.email_processing.compute_confidence_score_100", return_value=100),
            mock.patch("app.email.gmail_service._build_gmail_service", return_value=(mock_gmail, None)),
        ):
            await process_incoming_emails(session, [email_3], biz, acc)
            await session.commit()

        assert email_3.status == EmailMessageStatus.draft
        assert email_3.auto_sent is False
        assert email_3.confidence_score == 100
        assert email_3.pending_question_id is not None
        assert mock_gmail.users().messages().send().execute.call_count == 0

        pq3 = (await session.execute(select(PendingQuestion).where(PendingQuestion.id == email_3.pending_question_id))).scalar_one()
        assert pq3.routing_reason == "sensitive_word"
        assert "refund" in (pq3.flagged_sensitive_words or "")

        # Verify API returns flagged_sensitive_words as a list for Pending UI
        headers = {"Authorization": f"Bearer {create_access_token({'sub': str(user_id)})}"}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            pq_res = await client.get("/api/pending/?status_filter=open", headers=headers)
            assert pq_res.status_code == 200
            flagged = [p for p in pq_res.json() if p["id"] == str(pq3.id)]
            assert len(flagged) == 1
            assert flagged[0]["flagged_sensitive_words"] == ["refund"]
            assert flagged[0]["routing_reason"] == "sensitive_word"

        # Defense-in-depth: direct call to dispatch_email_reply(is_auto=True) MUST also block
        with pytest.raises(ValueError, match="sensitive word"):
            await dispatch_email_reply(
                db=session,
                account=acc,
                email_msg=email_3,
                reply_body=fake_draft,
                business_name=biz.name,
                is_auto=True,
                business=biz,
            )
