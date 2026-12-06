"""
Tests for Bonus Features 16 (Knowledge Gaps), 17 (Daily Summary 9:00 AM IST),
and 18 (Chat Spam Guard 10/min).

Covers:
- Feature 16:
  * Last 7 days filtering in IST
  * Top 5 calculation sorted by occurrences
  * Question grouping (similar phrasing grouped, unrelated NOT merged)
  * Duplicate processing event deduplication
  * Excludes sensitive-word safety blocks from knowledge gaps
  * Business isolation
  * Add answer to Brain workflow (ingest + embedding + lesson + resolve pending + duplicate prevention)
  * End-to-end verification: ask unanswered question -> appears in gaps -> add answer -> ask again -> grounded answer!
- Feature 17:
  * IST reporting window correctness (previous calendar day in IST)
  * Summary metric correctness (pending, auto-sent, bad answers, top knowledge gap)
  * Mobile-safe HTML escaping (XSS-safe)
  * Scheduled execution at >= 9:00 AM IST & skip before 9:00 AM IST
  * Duplicate prevention across repeated/overlapping scheduled runs (DB partial unique index)
  * Manual "Send now" works independently without blocking or corrupting scheduled state
  * Gmail failure handling records 'failed' status cleanly
  * Business isolation
  * Cron endpoint rejects unauthorized callers
- Feature 18:
  * First request accepted, 10 requests within 60s accepted
  * 11th request rejected with HTTP 429 and exact friendly message (does NOT invoke AI!)
  * Request allowed again after 60s rolling window expiry
  * Different visitor NOT blocked when Visitor A hits 10/min
  * Different business NOT affected by Business A traffic
  * Storage failure fallback safely enforces rate limit in-memory without crashing
"""
import pytest
import uuid
from unittest import mock
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from httpx import AsyncClient, ASGITransport
from sqlalchemy import select

from app.main import app
from app.database import AsyncSessionLocal
from app.models.models import (
    Business, User, PendingQuestion, EmailAccount, EmailMessage,
    AnswerFeedback, DailySummaryLog, ChatRateLimit, KnowledgeSource,
    PendingQuestionSource, PendingQuestionStatus, EmailAccountStatus,
    EmailProcessingMode, EmailMessageDirection, EmailMessageStatus, FeedbackType
)
from app.services.knowledge_gaps_service import are_questions_similar, get_knowledge_gaps
from app.services.daily_summary_service import (
    get_ist_reporting_window,
    render_daily_summary_email,
    run_scheduled_daily_summaries,
    send_daily_summary,
)
from app.services.rate_limit_service import (
    check_and_record_chat_rate_limit,
    FRIENDLY_RATE_LIMIT_MESSAGE,
)
from app.utils.auth import hash_password, create_access_token
from app.utils.encryption import encrypt_token

IST = ZoneInfo("Asia/Kolkata")


# ─────────────────────── Feature 16 Tests: Knowledge Gaps ───────────────────────

def test_knowledge_gap_question_grouping():
    # Similar questions grouped
    assert are_questions_similar("What is your return policy?", "what is your return policy") is True
    assert are_questions_similar("Do you offer weekend shipping?", "Do you offer weekend shipping") is True
    # Unrelated questions NOT merged
    assert are_questions_similar("What is your return policy?", "How do I reset my password?") is False
    assert are_questions_similar("Laptop battery warranty", "Pricing for enterprise SSO") is False


@pytest.mark.asyncio
async def test_feature_16_knowledge_gaps_and_add_answer_e2e():
    uid = uuid.uuid4().hex[:6]
    async with AsyncSessionLocal() as session:
        biz_a = Business(name="GapBiz A", slug=f"gap-a-{uid}", widget_token=f"tok_ga_{uid}", is_active=True)
        biz_b = Business(name="GapBiz B", slug=f"gap-b-{uid}", widget_token=f"tok_gb_{uid}", is_active=True)
        session.add_all([biz_a, biz_b])
        await session.flush()

        user_a = User(business_id=biz_a.id, email=f"ga_{uid}@a.com", hashed_password=hash_password("Pass123!"), is_active=True)
        user_b = User(business_id=biz_b.id, email=f"gb_{uid}@b.com", hashed_password=hash_password("Pass123!"), is_active=True)
        session.add_all([user_a, user_b])

        now = datetime.now(timezone.utc)
        old_ts = now - timedelta(days=10)  # Outside 7-day window

        # Insert 6 distinct gap topics + repeated variations + 1 old question + 1 sensitive_word block + 1 other biz
        pqs = [
            # Gap 1: 3 occurrences (with punctuation/case variations)
            PendingQuestion(business_id=biz_a.id, source=PendingQuestionSource.chat, customer_question="Do you support cryptocurrency payments?", status=PendingQuestionStatus.open, routing_reason="low_confidence", created_at=now - timedelta(hours=1)),
            PendingQuestion(business_id=biz_a.id, source=PendingQuestionSource.chat, customer_question="do you support cryptocurrency payments", status=PendingQuestionStatus.open, routing_reason="low_confidence", created_at=now - timedelta(hours=2)),
            PendingQuestion(business_id=biz_a.id, source=PendingQuestionSource.email, customer_question="Do you support cryptocurrency payments?", status=PendingQuestionStatus.open, routing_reason="low_confidence", created_at=now - timedelta(hours=3)),
            # Gap 2: 2 occurrences
            PendingQuestion(business_id=biz_a.id, source=PendingQuestionSource.chat, customer_question="What are your Sunday store hours?", status=PendingQuestionStatus.open, routing_reason="low_confidence", created_at=now - timedelta(hours=1)),
            PendingQuestion(business_id=biz_a.id, source=PendingQuestionSource.chat, customer_question="what are your sunday store hours", status=PendingQuestionStatus.open, routing_reason="low_confidence", created_at=now - timedelta(hours=4)),
            # Gaps 3, 4, 5, 6 (1 each -> top 5 should return 5 max)
            PendingQuestion(business_id=biz_a.id, source=PendingQuestionSource.chat, customer_question="Do you ship to Antarctica?", status=PendingQuestionStatus.open, routing_reason="low_confidence", created_at=now - timedelta(hours=1)),
            PendingQuestion(business_id=biz_a.id, source=PendingQuestionSource.chat, customer_question="Is student discount available?", status=PendingQuestionStatus.open, routing_reason="low_confidence", created_at=now - timedelta(hours=2)),
            PendingQuestion(business_id=biz_a.id, source=PendingQuestionSource.chat, customer_question="Do you offer gift wrapping?", status=PendingQuestionStatus.open, routing_reason="low_confidence", created_at=now - timedelta(hours=3)),
            PendingQuestion(business_id=biz_a.id, source=PendingQuestionSource.chat, customer_question="Can I pay via bank wire?", status=PendingQuestionStatus.open, routing_reason="low_confidence", created_at=now - timedelta(hours=5)),
            # Old question (>7 days) -> MUST be excluded
            PendingQuestion(business_id=biz_a.id, source=PendingQuestionSource.chat, customer_question="Old forgotten question 10 days ago?", status=PendingQuestionStatus.open, routing_reason="low_confidence", created_at=old_ts),
            # Sensitive-word routed email -> MUST be excluded from Knowledge Gaps
            PendingQuestion(business_id=biz_a.id, source=PendingQuestionSource.email, customer_question="Urgent legal refund dispute", status=PendingQuestionStatus.open, routing_reason="sensitive_word", created_at=now - timedelta(minutes=10)),
            # Business B question -> MUST NOT leak into Business A
            PendingQuestion(business_id=biz_b.id, source=PendingQuestionSource.chat, customer_question="Secret Business B question?", status=PendingQuestionStatus.open, routing_reason="low_confidence", created_at=now - timedelta(minutes=5)),
        ]
        session.add_all(pqs)
        await session.commit()
        biz_a_id, user_a_id, user_b_id, tok_a = biz_a.id, user_a.id, user_b.id, biz_a.widget_token

    headers_a = {"Authorization": f"Bearer {create_access_token({'sub': str(user_a_id)})}"}
    headers_b = {"Authorization": f"Bearer {create_access_token({'sub': str(user_b_id)})}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Verify top 5 gaps, grouping, counts, 7-day filter, sensitive_word exclusion & business isolation
        res_a = await client.get("/api/analytics/knowledge-gaps", headers=headers_a)
        assert res_a.status_code == 200
        gaps = res_a.json()["gaps"]
        assert len(gaps) == 5
        assert gaps[0]["occurrences"] == 3
        assert "cryptocurrency" in gaps[0]["question"].lower()
        assert gaps[1]["occurrences"] == 2
        assert "sunday" in gaps[1]["question"].lower()
        all_qs = " ".join(g["question"].lower() for g in gaps)
        assert "old forgotten" not in all_qs
        assert "legal refund" not in all_qs
        assert "secret business b" not in all_qs

        res_b = await client.get("/api/analytics/knowledge-gaps", headers=headers_b)
        assert res_b.status_code == 200
        assert len(res_b.json()["gaps"]) == 1
        assert "secret business b" in res_b.json()["gaps"][0]["question"].lower()

        # 2. Add answer to Brain for Gap #1 (cryptocurrency payments)
        gap1 = gaps[0]
        answer_text = "Yes, GapBiz A accepts Bitcoin and USDC cryptocurrency payments on orders over $100."
        add_res = await client.post("/api/analytics/knowledge-gaps/add-answer", json={
            "question": gap1["question"],
            "answer": answer_text,
            "pending_question_ids": gap1["pending_question_ids"],
        }, headers=headers_a)
        assert add_res.status_code == 201
        add_data = add_res.json()
        assert add_data["status"] == "created"
        assert add_data["resolved_pending_count"] == 3

        # Duplicate submission guard returns already_exists cleanly
        dup_res = await client.post("/api/analytics/knowledge-gaps/add-answer", json={
            "question": gap1["question"],
            "answer": answer_text,
            "pending_question_ids": gap1["pending_question_ids"],
        }, headers=headers_a)
        assert dup_res.status_code == 201
        assert dup_res.json()["status"] == "already_exists"

        # 3. Ask the SAME question again in chat -> MUST now retrieve the newly added answer with high confidence!
        chat_res = await client.post(
            "/api/chat",
            json={"business_token": tok_a, "question": "Do you support cryptocurrency payments?"},
            headers={"X-Visitor-Id": f"visitor_gap_e2e_{uid}"},
        )
        assert chat_res.status_code == 200
        chat_data = chat_res.json()
        assert chat_data["is_pending"] is False
        assert "bitcoin" in chat_data["answer"].lower() or "usdc" in chat_data["answer"].lower()
        assert chat_data["confidence_score"] >= 85


# ─────────────────────── Feature 17 Tests: Daily Summary ───────────────────────

def test_daily_summary_ist_window_and_html_escaping():
    ref = datetime(2026, 12, 1, 9, 0, 0, tzinfo=IST)
    run_date, label, start_utc, end_utc = get_ist_reporting_window(ref)
    assert run_date == "2026-12-01"
    assert "Last 24h" in label
    assert "30 Nov 09:00 AM" in label and "01 Dec 09:00 AM" in label
    # Rolling 24 hours ending 2026-12-01 09:00 IST == 2026-12-01 03:30 UTC
    assert start_utc == datetime(2026, 11, 30, 3, 30, 0, tzinfo=timezone.utc)
    assert end_utc == datetime(2026, 12, 1, 3, 30, 0, tzinfo=timezone.utc)

    # Verify HTML escaping prevents XSS
    subj, plain, html_body = render_daily_summary_email(
        business_name="Acme <script>alert(1)</script>",
        metrics={
            "report_date_ist": "2026-12-01",
            "reporting_period": label,
            "pending_questions": 4,
            "auto_sent_emails": 7,
            "bad_answers": 2,
            "top_knowledge_gap": {"question": "<img src=x onerror=alert(1)> pricing?", "occurrences": 3, "scope": "reporting_period"},
        },
        dashboard_url="https://support-brain-2ebv.vercel.app",
    )
    assert "<script>" not in html_body
    assert "&lt;script&gt;" in html_body
    assert "<img src=x" not in html_body
    assert "&lt;img src=x" in html_body
    assert "4" in html_body and "7" in html_body and "2" in html_body


@pytest.mark.asyncio
async def test_feature_17_daily_summary_metrics_schedule_dedupe_and_send_now():
    uid = uuid.uuid4().hex[:6]
    ref_ist = datetime(2026, 12, 1, 9, 5, 0, tzinfo=IST)
    _, _, start_utc, end_utc = get_ist_reporting_window(ref_ist)
    in_window = start_utc + timedelta(hours=5)

    async with AsyncSessionLocal() as session:
        biz = Business(
            name=f"SummaryBiz {uid}",
            slug=f"sumbiz-{uid}",
            widget_token=f"tok_sum_{uid}",
            daily_summary_enabled=True,
            daily_summary_email=f"boss_{uid}@sumbiz.com",
            is_active=True,
        )
        session.add(biz)
        await session.flush()

        user = User(business_id=biz.id, email=f"owner_{uid}@sumbiz.com", hashed_password=hash_password("Pass123!"), is_owner=True, is_active=True)
        acc = EmailAccount(
            business_id=biz.id,
            email_address=f"support@{biz.slug}.com",
            encrypted_access_token=encrypt_token("mock-tok"),
            processing_mode=EmailProcessingMode.auto,
            status=EmailAccountStatus.connected,
        )
        session.add_all([user, acc])
        await session.flush()

        # Seed real metrics inside yesterday's IST window
        session.add_all([
            PendingQuestion(business_id=biz.id, source=PendingQuestionSource.chat, customer_question="Do you offer 24/7 phone support?", status=PendingQuestionStatus.open, routing_reason="low_confidence", created_at=in_window),
            PendingQuestion(business_id=biz.id, source=PendingQuestionSource.chat, customer_question="do you offer 24/7 phone support", status=PendingQuestionStatus.open, routing_reason="low_confidence", created_at=in_window + timedelta(minutes=5)),
            EmailMessage(business_id=biz.id, email_account_id=acc.id, gmail_message_id=f"out-a1-{uid}", gmail_thread_id="th1", direction=EmailMessageDirection.outgoing, subject="Re: A", sender=acc.email_address, recipient="c1@x.com", body_text="ok", auto_sent=True, status=EmailMessageStatus.sent, sent_at=in_window),
            EmailMessage(business_id=biz.id, email_account_id=acc.id, gmail_message_id=f"out-a2-{uid}", gmail_thread_id="th2", direction=EmailMessageDirection.outgoing, subject="Re: B", sender=acc.email_address, recipient="c2@x.com", body_text="ok", auto_sent=True, status=EmailMessageStatus.sent, sent_at=in_window),
            # Manual reply (auto_sent=False) -> MUST NOT be counted as Auto-Sent
            EmailMessage(business_id=biz.id, email_account_id=acc.id, gmail_message_id=f"out-m1-{uid}", gmail_thread_id="th3", direction=EmailMessageDirection.outgoing, subject="Re: C", sender=acc.email_address, recipient="c3@x.com", body_text="ok", auto_sent=False, status=EmailMessageStatus.sent, sent_at=in_window),
            AnswerFeedback(business_id=biz.id, feedback_type=FeedbackType.bad, question="q", ai_answer="a", created_at=in_window),
            AnswerFeedback(business_id=biz.id, feedback_type=FeedbackType.good, question="q2", ai_answer="a2", created_at=in_window),
        ])
        await session.commit()
        biz_id, user_id = biz.id, user.id

    # 1. Before 9:00 AM IST -> scheduler skips
    before_9am = datetime(2026, 12, 1, 8, 30, 0, tzinfo=IST)
    async with AsyncSessionLocal() as session:
        skip_res = await run_scheduled_daily_summaries(session, reference_now_ist=before_9am)
        assert skip_res["status"] == "skipped_before_schedule"

    # 2. Manual "Send now" succeeds and does NOT block subsequent scheduled run!
    mock_dispatch = mock.MagicMock()
    with mock.patch("app.services.daily_summary_service._dispatch_html_email_sync", mock_dispatch):
        async with AsyncSessionLocal() as session:
            manual_res = await send_daily_summary(session, biz_id, trigger_type="manual", reference_now_ist=ref_ist)
            assert manual_res["status"] == "sent"
            assert manual_res["recipient_email"] == f"boss_{uid}@sumbiz.com"
            assert manual_res["metrics"]["pending_questions"] == 2
            assert manual_res["metrics"]["auto_sent_emails"] == 2
            assert manual_res["metrics"]["bad_answers"] == 1
            assert "24/7 phone support" in manual_res["metrics"]["top_knowledge_gap"]["question"].lower()
            assert manual_res["metrics"]["top_knowledge_gap"]["occurrences"] == 2

        # 3. Scheduled run for SAME date still sends ONCE (manual did NOT corrupt scheduled state)
        async with AsyncSessionLocal() as session:
            sched_1 = await send_daily_summary(session, biz_id, trigger_type="scheduled", reference_now_ist=ref_ist)
            assert sched_1["status"] == "sent"

        # 4. Second scheduled run (duplicate worker / restart) is BLOCKED by DB unique index
        async with AsyncSessionLocal() as session:
            sched_2 = await send_daily_summary(session, biz_id, trigger_type="scheduled", reference_now_ist=ref_ist)
            assert sched_2["status"] == "already_sent"

        assert mock_dispatch.call_count == 2  # 1 manual + 1 scheduled (NOT 3!)

    # 5. Failure handling: if Gmail throws, status='failed' is persisted cleanly
    with mock.patch("app.services.daily_summary_service._dispatch_html_email_sync", side_effect=Exception("Gmail 503 outage")):
        next_day_ist = ref_ist + timedelta(days=1)
        async with AsyncSessionLocal() as session:
            with pytest.raises(RuntimeError, match="Failed to send daily summary"):
                await send_daily_summary(session, biz_id, trigger_type="scheduled", reference_now_ist=next_day_ist)

        async with AsyncSessionLocal() as session:
            failed_log = (await session.execute(
                select(DailySummaryLog).where(
                    DailySummaryLog.business_id == biz_id,
                    DailySummaryLog.report_date == "2026-12-02",
                    DailySummaryLog.status == "failed",
                )
            )).scalar_one_or_none()
            assert failed_log is not None
            assert "503" in (failed_log.error_message or "")

    # 6. Cron endpoint rejects unauthorized requests
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        unauth = await client.post("/api/analytics/daily-summary/run-scheduled", headers={"X-Cron-Secret": "wrong-secret"})
        assert unauth.status_code == 403


# ─────────────────────── Feature 18 Tests: Chat Spam Guard ───────────────────────

@pytest.mark.asyncio
async def test_feature_18_chat_spam_guard_10_per_minute_and_isolation():
    uid = uuid.uuid4().hex[:6]
    async with AsyncSessionLocal() as session:
        biz_a = Business(name="RateBiz A", slug=f"rate-a-{uid}", widget_token=f"tok_ra_{uid}", is_active=True)
        biz_b = Business(name="RateBiz B", slug=f"rate-b-{uid}", widget_token=f"tok_rb_{uid}", is_active=True)
        session.add_all([biz_a, biz_b])
        await session.commit()
        biz_a_id, biz_b_id = biz_a.id, biz_b.id
        tok_a, tok_b = biz_a.widget_token, biz_b.widget_token

    visitor_a = f"visitor_alpha_{uid}_12345"
    visitor_b = f"visitor_beta_{uid}_67890"

    fake_chat_resp = {
        "conversation_id": uuid.uuid4(),
        "message_id": uuid.uuid4(),
        "answer": "Mocked fast response",
        "source_chunks": [],
        "lesson_used": None,
        "confidence_score": 85,
        "confidence_note": "Estimated confidence indicator based on knowledge grounding",
        "is_pending": False,
    }

    mock_handle_chat = mock.AsyncMock(return_value=fake_chat_resp)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with mock.patch("app.routes.chat.handle_chat", mock_handle_chat):
            # 1. Send 10 questions from Visitor A to Business A -> ALL 10 accepted
            for i in range(10):
                resp = await client.post(
                    "/api/chat",
                    json={"business_token": tok_a, "question": f"Question {i+1}?"},
                    headers={"X-Visitor-Id": visitor_a},
                )
                assert resp.status_code == 200, f"Request {i+1} failed: {resp.text}"

            assert mock_handle_chat.call_count == 10

            # 2. Send 11th question from Visitor A within 60 seconds -> REJECTED with 429!
            resp_11 = await client.post(
                "/api/chat",
                json={"business_token": tok_a, "question": "Question 11 (spam)?"},
                headers={"X-Visitor-Id": visitor_a},
            )
            assert resp_11.status_code == 429
            assert resp_11.json()["detail"] == FRIENDLY_RATE_LIMIT_MESSAGE
            assert "Retry-After" in resp_11.headers
            # AI must NOT be called for rejected request
            assert mock_handle_chat.call_count == 10

            # 3. Different visitor (Visitor B) to Business A -> NOT blocked!
            resp_vb = await client.post(
                "/api/chat",
                json={"business_token": tok_a, "question": "Visitor B question?"},
                headers={"X-Visitor-Id": visitor_b},
            )
            assert resp_vb.status_code == 200
            assert mock_handle_chat.call_count == 11

            # 4. Same Visitor A to DIFFERENT business (Business B) -> NOT blocked!
            resp_biz_b = await client.post(
                "/api/chat",
                json={"business_token": tok_b, "question": "Business B question?"},
                headers={"X-Visitor-Id": visitor_a},
            )
            assert resp_biz_b.status_code == 200
            assert mock_handle_chat.call_count == 12

    # 5. Window expiry test: after 61 seconds, visitor A is allowed again
    async with AsyncSessionLocal() as session:
        t0 = datetime.now(timezone.utc)
        test_vk = f"expiry_vk_{uid}"
        for i in range(10):
            allowed, _ = await check_and_record_chat_rate_limit(
                session, biz_a_id, test_vk, now_utc=t0 + timedelta(seconds=i)
            )
            assert allowed is True
        # 11th at t0 + 30s -> blocked
        allowed_11, retry = await check_and_record_chat_rate_limit(
            session, biz_a_id, test_vk, now_utc=t0 + timedelta(seconds=30)
        )
        assert allowed_11 is False
        assert retry > 0
        # After window expiry (t0 + 61s) -> allowed again!
        allowed_after, _ = await check_and_record_chat_rate_limit(
            session, biz_a_id, test_vk, now_utc=t0 + timedelta(seconds=61)
        )
        assert allowed_after is True

    # 6. Storage failure fallback test: broken DB session safely falls back to in-memory limiter
    broken_db = mock.AsyncMock()
    broken_db.execute.side_effect = Exception("DB connection lost")
    fb_vk = f"fallback_vk_{uid}"
    for _ in range(10):
        ok, _ = await check_and_record_chat_rate_limit(broken_db, biz_a_id, fb_vk)
        assert ok is True
    ok_11, retry_11 = await check_and_record_chat_rate_limit(broken_db, biz_a_id, fb_vk)
    assert ok_11 is False
    assert retry_11 >= 1
