"""
Tests verifying Support Brain remains 100% functional (Chat + Public Email Inquiry + Daily Summary)
even when Google Gemini returns '400 User location is not supported for the API use.' on a cloud host.
"""
import pytest
import uuid
from unittest import mock
from datetime import datetime
from zoneinfo import ZoneInfo
from httpx import AsyncClient, ASGITransport

from app.main import app
from app.database import AsyncSessionLocal
from app.models.models import (
    Business, User, KnowledgeSource, KnowledgeChunk, EmailAccount,
    KnowledgeSourceType, EmailAccountStatus, EmailProcessingMode,
)
from app.services.daily_summary_service import run_scheduled_daily_summaries
from app.utils.auth import hash_password
from app.utils.encryption import encrypt_token

IST = ZoneInfo("Asia/Kolkata")


@pytest.mark.asyncio
async def test_chat_and_email_inquiry_survive_gemini_geo_block():
    """
    Simulates Render receiving '400 User location is not supported for the API use.'
    from Google Gemini API on both embed_content and generate_content.
    Verifies:
      1. POST /api/chat answers grounded questions cleanly (HTTP 200, not 500) using lexical DB fallback.
      2. Unknown questions still route to Pending Questions (is_pending=True).
      3. POST /api/chat/public/email-inquiry succeeds cleanly (HTTP 200, not 500).
    """
    uid = uuid.uuid4().hex[:6]
    slug = f"geotest-{uid}"
    token = f"sb_pub_geo_{uid}"

    async with AsyncSessionLocal() as session:
        biz = Business(
            name="GeoTest Electronics",
            slug=slug,
            widget_token=token,
            daily_summary_enabled=False,
            is_active=True,
        )
        session.add(biz)
        await session.flush()

        user = User(
            business_id=biz.id,
            email=f"geo_{uid}@example.com",
            full_name="Geo Owner",
            hashed_password=hash_password("Pass123!"),
            is_active=True,
        )
        ks = KnowledgeSource(
            business_id=biz.id,
            title="Laptop Price Catalog",
            source_type=KnowledgeSourceType.text,
            is_processed=True,
            chunk_count=1,
        )
        session.add_all([user, ks])
        await session.flush()

        chunk = KnowledgeChunk(
            business_id=biz.id,
            source_id=ks.id,
            chunk_index=0,
            content="Laptop BCD-LP101 price is 55,000 INR with 1 year hardware warranty.",
            embedding=None,
            token_count=12,
        )
        acc = EmailAccount(
            business_id=biz.id,
            email_address=f"support@{slug}.com",
            encrypted_access_token=encrypt_token("mock-tok"),
            processing_mode=EmailProcessingMode.review,
            status=EmailAccountStatus.connected,
        )
        session.add_all([chunk, acc])
        await session.commit()

    geo_err = Exception("400 User location is not supported for the API use.")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with (
            mock.patch("google.generativeai.embed_content", side_effect=geo_err),
            mock.patch("app.ai.gemini_client.call_llm", return_value=""),
        ):
            # 1. Grounded question succeeds with 200 OK
            r1 = await client.post(
                "/api/chat",
                json={"business_slug": slug, "question": "what is the price of laptops"},
                headers={"X-Visitor-Id": f"geo_visitor_{uid}_0001"},
            )
            assert r1.status_code == 200, r1.text
            d1 = r1.json()
            assert d1["is_pending"] is False
            assert "55,000" in d1["answer"]
            assert d1["confidence_score"] >= 50
            assert len(d1["source_chunks"]) >= 1

            # 2. Unrelated question still properly falls back to Pending
            r2 = await client.post(
                "/api/chat",
                json={"business_slug": slug, "question": "do you sell underwater submarines"},
                headers={"X-Visitor-Id": f"geo_visitor_{uid}_0001"},
            )
            assert r2.status_code == 200, r2.text
            d2 = r2.json()
            assert d2["is_pending"] is True
            assert "team will reply" in d2["answer"].lower()

            # 3. Public email inquiry succeeds with 200 OK (no 500 crash!)
            r3 = await client.post(
                "/api/chat/public/email-inquiry",
                json={
                    "business_slug": slug,
                    "sender_name": "Customer",
                    "sender_email": "cust@example.com",
                    "subject": "Laptop Pricing",
                    "message": "What is the price of laptops?",
                },
            )
            assert r3.status_code == 200, r3.text
            assert r3.json()["status"] == "success"


@pytest.mark.asyncio
async def test_scheduler_skips_incomplete_oauth_accounts_without_refresh_token():
    """Verify accounts without a refresh token are skipped cleanly and don't spam RefreshError every 60s."""
    uid = uuid.uuid4().hex[:6]
    async with AsyncSessionLocal() as session:
        biz = Business(
            name=f"NoRefreshBiz {uid}",
            slug=f"noref-{uid}",
            widget_token=f"tok_nr_{uid}",
            daily_summary_enabled=True,
            is_active=True,
        )
        session.add(biz)
        await session.flush()

        # Gmail account with NO refresh token (e.g. incomplete or mock test account)
        acc = EmailAccount(
            business_id=biz.id,
            email_address=f"support@noref-{uid}.com",
            encrypted_access_token=encrypt_token("mock-only-no-refresh"),
            encrypted_refresh_token=None,
            processing_mode=EmailProcessingMode.review,
            status=EmailAccountStatus.connected,
        )
        session.add(acc)
        await session.commit()
        biz_id = biz.id

    ref_ist = datetime(2026, 12, 6, 15, 30, 0, tzinfo=IST)
    async with AsyncSessionLocal() as session:
        res = await run_scheduled_daily_summaries(session, reference_now_ist=ref_ist)
        # Our incomplete business must NOT appear as failed
        failed_ids = [d["business_id"] for d in res.get("details", []) if d.get("status") == "failed"]
        assert str(biz_id) not in failed_ids
