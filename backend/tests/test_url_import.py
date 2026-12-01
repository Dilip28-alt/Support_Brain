"""
Tests for Website URL Import, SSRF Redirect Protection, Graceful 403 Handling,
Multi-Tenant Isolation, and Chatbot RAG Retrieval.
"""
import pytest
import uuid
from unittest import mock
import httpx
from fastapi import HTTPException
from httpx import AsyncClient, ASGITransport

from app.main import app
from app.utils.security import validate_public_url, safe_fetch_public_url


@pytest.mark.asyncio
async def test_ssrf_blocks_direct_and_redirect_to_internal_targets():
    """Verify SSRF protection blocks direct private/metadata URLs AND redirects to internal IPs."""
    # 1. Direct internal URLs must fail with HTTP 400
    for bad_url in [
        "http://127.0.0.1:8000/health",
        "http://localhost:8000/api/docs",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/secret",
        "http://192.168.1.1/admin",
        "http://metadata.google.internal/computeMetadata/v1/",
        "file:///etc/passwd",
    ]:
        with pytest.raises(HTTPException) as exc:
            validate_public_url(bad_url)
        assert exc.value.status_code == 400, f"Expected 400 for {bad_url}"

    # 2. Redirect from a public domain to cloud metadata IP must be blocked BEFORE following!
    redirect_resp = httpx.Response(
        status_code=302,
        headers={"location": "http://169.254.169.254/latest/meta-data/"},
    )
    mock_get = mock.AsyncMock(return_value=redirect_resp)
    with mock.patch("httpx.AsyncClient.get", mock_get):
        with pytest.raises(HTTPException) as exc:
            await safe_fetch_public_url("https://example.com/start-redirect")
        assert exc.value.status_code == 400
        assert "prohibited internal IP" in exc.value.detail
        # Must only have called GET once (for the initial public URL, NEVER for 169.254.169.254)
        assert mock_get.call_count == 1

    # 3. Redirect from a public domain to localhost must also be blocked
    redirect_local = httpx.Response(
        status_code=301,
        headers={"location": "http://127.0.0.1:8000/health"},
    )
    mock_get_2 = mock.AsyncMock(return_value=redirect_local)
    with mock.patch("httpx.AsyncClient.get", mock_get_2):
        with pytest.raises(HTTPException) as exc:
            await safe_fetch_public_url("https://example.com/local-redirect")
        assert exc.value.status_code == 400
        assert mock_get_2.call_count == 1


@pytest.mark.asyncio
async def test_graceful_403_handling_when_site_blocks_bots():
    """Verify sites that still return 403 produce a clean, actionable user error message."""
    blocked_resp = httpx.Response(status_code=403, text="Access Denied")
    with mock.patch("httpx.AsyncClient.get", mock.AsyncMock(return_value=blocked_resp)):
        with pytest.raises(HTTPException) as exc:
            await safe_fetch_public_url("https://example.com/protected-page")
        assert exc.value.status_code == 422
        assert "HTTP 403" in exc.value.detail
        assert "Add Plain Text" in exc.value.detail


@pytest.mark.asyncio
async def test_live_public_url_and_wikipedia_import_and_chat_retrieval():
    """
    End-to-end live test:
    1. Import https://example.com -> succeeds, saved in Business A Knowledge Sources, isolated from Business B.
    2. Import https://en.wikipedia.org/wiki/Laptop -> succeeds with Wikimedia-compliant UA,
       cleaned & chunked, visible in Knowledge Sources, and retrievable by the chatbot.
    """
    uid = uuid.uuid4().hex[:6]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Register Business A and Business B
        reg_a = await client.post("/api/auth/register", json={
            "business_name": f"URL Biz A {uid}",
            "full_name": "Owner A",
            "email": f"url_a_{uid}@example.com",
            "password": "Password123!",
        })
        assert reg_a.status_code == 201
        token_a = reg_a.json()["access_token"]
        widget_token_a = reg_a.json()["widget_token"]
        headers_a = {"Authorization": f"Bearer {token_a}"}

        reg_b = await client.post("/api/auth/register", json={
            "business_name": f"URL Biz B {uid}",
            "full_name": "Owner B",
            "email": f"url_b_{uid}@example.com",
            "password": "Password123!",
        })
        assert reg_b.status_code == 201
        headers_b = {"Authorization": f"Bearer {reg_b.json()['access_token']}"}

        # 1. Import https://example.com
        res_ex = await client.post("/api/knowledge/url", json={
            "url": "https://example.com",
        }, headers=headers_a)
        assert res_ex.status_code == 201, res_ex.text
        ex_src = res_ex.json()
        assert ex_src["source_type"] == "url"
        assert ex_src["source_url"] == "https://example.com"
        assert ex_src["is_processed"] is True
        assert ex_src["chunk_count"] >= 1
        assert "Example Domain" in ex_src["title"]

        # 2. Import https://en.wikipedia.org/wiki/Laptop (the exact URL reported by user!)
        res_wiki = await client.post("/api/knowledge/url", json={
            "url": "https://en.wikipedia.org/wiki/Laptop",
        }, headers=headers_a)
        assert res_wiki.status_code == 201, res_wiki.text
        wiki_src = res_wiki.json()
        assert wiki_src["source_type"] == "url"
        assert "en.wikipedia.org/wiki/Laptop" in wiki_src["source_url"]
        assert wiki_src["is_processed"] is True
        assert wiki_src["chunk_count"] >= 1
        assert "Laptop" in wiki_src["title"]

        # 3. Verify both appear in Business A Knowledge Sources and NOT in Business B
        list_a = await client.get("/api/knowledge/sources", headers=headers_a)
        assert list_a.status_code == 200
        ids_a = {s["id"] for s in list_a.json()}
        assert ex_src["id"] in ids_a
        assert wiki_src["id"] in ids_a

        list_b = await client.get("/api/knowledge/sources", headers=headers_b)
        assert list_b.status_code == 200
        assert len(list_b.json()) == 0

        # 4. Verify chatbot retrieves imported Wikipedia laptop content for Business A
        chat_res = await client.post(
            "/api/chat",
            json={
                "business_token": widget_token_a,
                "question": "What is a laptop computer and how is it powered?",
            },
            headers={"X-Visitor-Id": f"url_test_visitor_{uid}"},
        )
        assert chat_res.status_code == 200, chat_res.text
        chat_data = chat_res.json()
        assert chat_data["is_pending"] is False
        assert len(chat_data["source_chunks"]) >= 1
        assert any("Laptop" in (c.get("source_title") or "") for c in chat_data["source_chunks"])
        assert chat_data["confidence_score"] > 50
