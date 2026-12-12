from __future__ import annotations

import base64
import re
from typing import Optional
from urllib.parse import unquote, urlsplit


_URL_LIKE_RE = re.compile(r"^\s*(?:https?://|www\.)", re.IGNORECASE)
_LINKEDIN_PATH_RE = re.compile(
    r"(?:linkedin\.com)?/(in|company)/([^/?#]+)", re.IGNORECASE
)
_HEX_SUFFIX_RE = re.compile(r"^[0-9a-f]{6,12}$", re.IGNORECASE)
_UUID_RE = re.compile(
    r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$",
    re.IGNORECASE,
)
_THREAD_TOKEN_DECODED_UUID_RE = re.compile(
    r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:_\d+)?$",
    re.IGNORECASE,
)
_CONV_URN_TOKEN_RE = re.compile(
    r"^urn:li:msg_conversation:\([^,]+,2-([^)]+)\)$",
    re.IGNORECASE,
)


def is_url_like(value: Optional[str]) -> bool:
    """Return True when `value` looks like an HTTP(S) or www URL rather than a person's name."""
    if not value:
        return False
    return bool(_URL_LIKE_RE.match(value))


def sanitize_display_name(value: Optional[str]) -> Optional[str]:
    """Strip whitespace and reject raw URL strings as display names."""
    if not value:
        return None
    cleaned = " ".join(value.split()).strip()
    if not cleaned or is_url_like(cleaned):
        return None
    return cleaned


def extract_linkedin_slug(value: Optional[str]) -> Optional[str]:
    """Extract and URL-decode the LinkedIn `/in/<slug>` or `/company/<slug>` identifier."""
    if not value:
        return None
    match = _LINKEDIN_PATH_RE.search(value)
    if not match:
        return None
    slug = unquote(match.group(2)).strip().strip("/")
    return slug or None


def normalize_linkedin_profile_url(url: Optional[str]) -> Optional[str]:
    """Strip query/fragment tracking parameters and trailing slashes from profile URLs."""
    if not url:
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    match = _LINKEDIN_PATH_RE.search(cleaned)
    if match:
        kind = match.group(1).lower()
        slug = unquote(match.group(2)).strip().strip("/")
        if slug:
            return f"https://www.linkedin.com/{kind}/{slug}"
    parts = urlsplit(cleaned)
    if parts.scheme and parts.netloc:
        path = unquote(parts.path).rstrip("/")
        return f"{parts.scheme.lower()}://{parts.netloc.lower()}{path}"
    return cleaned.rstrip("/") or None


def humanize_slug(slug_or_url: Optional[str]) -> Optional[str]:
    """Convert a LinkedIn vanity slug (or URL) into a readable display name."""
    if not slug_or_url:
        return None
    slug = extract_linkedin_slug(slug_or_url)
    if not slug:
        raw = slug_or_url.strip().split("?", 1)[0].split("#", 1)[0].strip("/")
        slug = unquote(raw)
    if not slug or is_url_like(slug):
        return None

    tokens = [tok for tok in re.split(r"[-_]+", slug) if tok]
    if len(tokens) >= 2:
        last = tokens[-1]
        if _HEX_SUFFIX_RE.match(last) and any(ch.isdigit() for ch in last):
            tokens = tokens[:-1]
    if not tokens:
        return None
    return " ".join(tok.capitalize() if tok.islower() else tok for tok in tokens)


def best_person_display_name(
    *,
    display_name: Optional[str] = None,
    vanity_name: Optional[str] = None,
    username: Optional[str] = None,
    profile_url: Optional[str] = None,
    fallback_id: str = "",
) -> str:
    """Choose the cleanest human-readable Person name without using raw URLs."""
    clean_display = sanitize_display_name(display_name)
    if clean_display:
        return clean_display

    for candidate in (vanity_name, profile_url, username):
        humanized = humanize_slug(candidate)
        if humanized:
            return humanized

    return fallback_id or "Unknown"


def canonicalize_linkedin_thread_id(raw_id: Optional[str]) -> Optional[str]:
    """Normalize LinkedIn conversation thread tokens (`2-<base64>` / `msg_conversation` URNs) to bare UUIDs."""
    if not raw_id:
        return None
    cleaned = unquote(raw_id).strip().strip("/")
    if not cleaned:
        return None

    uuid_m = _UUID_RE.match(cleaned)
    if uuid_m:
        return uuid_m.group(1).lower()

    token: Optional[str] = None
    urn_m = _CONV_URN_TOKEN_RE.match(cleaned)
    if urn_m:
        token = urn_m.group(1).strip()
    elif cleaned.startswith("2-"):
        token = cleaned[2:].strip()

    if token:
        padded = token + "=" * (-len(token) % 4)
        for decode_fn in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                decoded = decode_fn(padded).decode("utf-8", errors="replace").strip("\x00\r\n ")
            except Exception:
                continue
            decoded_m = _THREAD_TOKEN_DECODED_UUID_RE.match(decoded)
            if decoded_m:
                return decoded_m.group(1).lower()

    return cleaned
