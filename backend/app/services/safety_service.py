"""
Never-Auto-Send Sensitive Word Safety Service (Bonus Feature — Step 15).

Detects business-configured sensitive words in incoming email subjects and bodies
using case-insensitive word-boundary matching to prevent false substring matches.
"""
import json
import re
from typing import List, Optional, Set, Union
from app.utils.html_utils import clean_html_to_text, is_html_content

MAX_WORDS_PER_BUSINESS = 100
MAX_WORD_LENGTH = 80


def parse_sensitive_words(raw: Optional[Union[str, List[str]]]) -> List[str]:
    """Parse stored JSON list (or Python list) of sensitive words cleanly."""
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(w).strip().lower() for w in raw if str(w).strip()]
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(w).strip().lower() for w in parsed if str(w).strip()]
    except Exception:
        pass
    return []


def normalize_sensitive_words(words: List[str]) -> List[str]:
    """
    Validate, trim, lowercase, and deduplicate a list of sensitive words.
    Raises ValueError on invalid entries.
    """
    if not isinstance(words, list):
        raise ValueError("never_auto_send_words must be a list of strings")

    cleaned: List[str] = []
    seen: Set[str] = set()
    for item in words:
        if not isinstance(item, str):
            raise ValueError("Each sensitive word must be a string")
        w = re.sub(r"\s+", " ", item.strip()).lower()
        if not w:
            continue
        if len(w) > MAX_WORD_LENGTH:
            raise ValueError(f"Sensitive word '{w[:20]}...' exceeds maximum length of {MAX_WORD_LENGTH} characters")
        if w not in seen:
            seen.add(w)
            cleaned.append(w)

    if len(cleaned) > MAX_WORDS_PER_BUSINESS:
        raise ValueError(f"Maximum of {MAX_WORDS_PER_BUSINESS} sensitive words allowed per business")

    return cleaned


def serialize_sensitive_words(words: List[str]) -> str:
    return json.dumps(normalize_sensitive_words(words))


def detect_sensitive_words(
    subject: Optional[str],
    body: Optional[str],
    configured_words: Optional[Union[List[str], str]],
) -> List[str]:
    """
    Detect configured sensitive words in email subject + extracted plain-text body.
    - Case-insensitive matching.
    - Uses word-boundary assertions (?<!\\w)...(?!\\w) so unrelated words that
      merely contain the character sequence (e.g., 'start' for 'art', or 'prefunded'
      for 'refund') are NOT falsely matched.
    - Handles raw HTML safely by converting to readable text first.
    Returns deduplicated list of matched configured words.
    """
    words = parse_sensitive_words(configured_words)
    if not words:
        return []

    clean_subject = clean_html_to_text(subject) if is_html_content(subject) else (subject or "")
    clean_body = clean_html_to_text(body) if is_html_content(body) else (body or "")
    combined = f"{clean_subject}\n{clean_body}"

    if not combined.strip():
        return []

    matched: List[str] = []
    for word in words:
        # Word-boundary matching: works cleanly for single words and multi-word phrases
        pattern = re.compile(rf"(?<!\w){re.escape(word)}(?!\w)", re.IGNORECASE)
        if pattern.search(combined):
            matched.append(word)

    return matched
