"""
Security utilities: SSRF protection, URL validation, and safe HTTP fetching
with per-hop redirect validation.
"""
import ipaddress
import socket
from typing import Tuple
from urllib.parse import urlparse, urljoin

import httpx
from fastapi import HTTPException

MAX_REDIRECTS = 5
MAX_RESPONSE_BYTES = 5 * 1024 * 1024  # 5 MB HTML cap

# RFC / Wikimedia-compliant descriptive User-Agent (identifies client + URL/contact)
DEFAULT_FETCH_HEADERS = {
    "User-Agent": (
        "SupportBrain/1.0 "
        "(https://support-brain-2ebv.vercel.app; contact: support@supportbrain.app) "
        "httpx"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,text/plain;q=0.8,*/*;q=0.5",
    "Accept-Language": "en-US,en;q=0.9",
}

BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "127.0.0.1",
    "::1",
    "0.0.0.0",
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
}


def validate_public_url(url: str) -> str:
    """
    Validate that a URL is a legitimate public HTTP/HTTPS web URL and prevent SSRF attacks.
    Blocks localhost, private IPs, link-local cloud metadata endpoints, unspecified/reserved IPs,
    and non-HTTP protocols.
    """
    if not url or not isinstance(url, str):
        raise HTTPException(status_code=400, detail="A valid HTTP or HTTPS URL is required.")

    url = url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(
            status_code=400,
            detail="Invalid URL scheme. Only HTTP and HTTPS are permitted.",
        )

    hostname = parsed.hostname
    if not hostname:
        raise HTTPException(
            status_code=400,
            detail="Invalid URL: hostname could not be determined.",
        )

    lowered = hostname.lower().rstrip(".")
    if lowered in BLOCKED_HOSTNAMES or lowered.endswith(".local") or lowered.endswith(".internal"):
        raise HTTPException(
            status_code=400,
            detail="Access to local or internal endpoints is prohibited.",
        )

    # Resolve hostname to IP(s) to protect against internal subnets and cloud metadata IPs
    try:
        addr_info = socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror:
        raise HTTPException(
            status_code=400,
            detail=f"Could not resolve hostname '{hostname}'. Please verify the URL is correct.",
        )

    if not addr_info:
        raise HTTPException(
            status_code=400,
            detail=f"No IP addresses resolved for hostname '{hostname}'.",
        )

    for entry in addr_info:
        ip_str = entry[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
            # Also unwrap IPv4-mapped IPv6 addresses (e.g. ::ffff:127.0.0.1)
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            if (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_reserved
                or ip.is_multicast
                or ip.is_unspecified
            ):
                raise HTTPException(
                    status_code=400,
                    detail=f"Target URL resolves to a prohibited internal IP address ({ip_str}).",
                )
        except ValueError:
            continue

    return url


async def safe_fetch_public_url(url: str) -> Tuple[str, str, str]:
    """
    Safely fetch a public HTTP/HTTPS webpage while:
      1. Validating the initial URL AND every redirect target against SSRF filters.
      2. Sending RFC/Wikimedia-compliant descriptive headers (fixes 403 on Wikipedia and similar sites).
      3. Enforcing timeouts, max redirects, response byte cap, and HTML/text Content-Type validation.
      4. Returning clear, user-friendly HTTP error messages when a target website blocks automated requests.

    Returns: (final_url, response_text, content_type)
    """
    current_url = validate_public_url(url)
    timeout = httpx.Timeout(20.0, connect=8.0)

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        for _hop in range(MAX_REDIRECTS + 1):
            try:
                response = await client.get(current_url, headers=DEFAULT_FETCH_HEADERS)
            except httpx.TimeoutException:
                raise HTTPException(
                    status_code=422,
                    detail="Timed out waiting for the website to respond. Please check the URL and try again.",
                )
            except httpx.RequestError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"Could not connect to the target website ({type(exc).__name__}). Please verify the URL is reachable.",
                )

            # Manually follow redirects with strict SSRF validation on EVERY hop
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    raise HTTPException(
                        status_code=422,
                        detail="The target website returned a redirect without a destination URL.",
                    )
                next_url = urljoin(current_url, location)
                current_url = validate_public_url(next_url)
                continue

            # Handle HTTP error status codes gracefully with useful user-facing messages
            if response.status_code in (401, 403):
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"The target website blocked automated access (HTTP {response.status_code}). "
                        "Some sites restrict server-side fetching. Please try another public URL, "
                        "or copy the page text and import it via 'Add Plain Text'."
                    ),
                )
            if response.status_code == 404:
                raise HTTPException(
                    status_code=422,
                    detail="Webpage not found (HTTP 404). Please verify the URL exists and is publicly accessible.",
                )
            if response.status_code == 429:
                raise HTTPException(
                    status_code=422,
                    detail="The target website rate-limited our fetch request (HTTP 429). Please wait a moment and try again.",
                )
            if response.status_code >= 500:
                raise HTTPException(
                    status_code=422,
                    detail=f"The target website returned a server error (HTTP {response.status_code}). Please try again later.",
                )
            if response.status_code >= 400:
                raise HTTPException(
                    status_code=422,
                    detail=f"Could not fetch webpage (HTTP {response.status_code}). Please verify the URL is publicly accessible.",
                )

            # Validate content type (HTML or plain text only)
            content_type = (response.headers.get("content-type") or "").lower()
            allowed_types = ("text/html", "application/xhtml+xml", "text/plain")
            if content_type and not any(t in content_type for t in allowed_types):
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"Unsupported webpage content type '{content_type.split(';')[0]}'. "
                        "Only HTML webpages and plain text URLs can be imported here (use 'Upload PDF' for PDF files)."
                    ),
                )

            # Guard against oversized responses
            raw_bytes = response.content
            if len(raw_bytes) > MAX_RESPONSE_BYTES:
                raw_bytes = raw_bytes[:MAX_RESPONSE_BYTES]
            encoding = response.encoding or "utf-8"
            text_body = raw_bytes.decode(encoding, errors="replace")
            return current_url, text_body, content_type

        raise HTTPException(
            status_code=422,
            detail=f"Too many redirects (exceeded {MAX_REDIRECTS} hops) while fetching the URL.",
        )
