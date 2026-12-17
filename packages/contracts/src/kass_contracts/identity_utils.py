from __future__ import annotations

import base64
import hashlib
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
_ACTIVITY_URN_RE = re.compile(
    r"(urn:li:(?:activity|ugcPost|share|fsd_update|groupPost|comment):(?:\([^)]+\)|\d+))",
    re.IGNORECASE,
)
_SLUG_ACTIVITY_ID_RE = re.compile(r"-(activity|ugcPost|share)-(\d+)(?:-[a-z0-9]+)?/?(?:$|[?#])", re.IGNORECASE)
_NATIVE_NOTIFICATION_URN_RE = re.compile(
    r"(urn:li:(?:fsd_)?notification:(?:\([^)]+\)|[A-Za-z0-9_:-]+))",
    re.IGNORECASE,
)
_VOLATILE_NOTIF_PREFIX_RE = re.compile(
    r"^\s*(?:unread notification\.?\s*|more options\s*)+",
    re.IGNORECASE,
)
_VOLATILE_NOTIF_COUNTS_RE = re.compile(
    r"\b\d[\d,]*\s+(?:reaction|reactions|comment|comments|repost|reposts|impression|impressions|reply|replies)\b"
    r"|\b\d+\s*(?:m|min|mins|h|hr|hrs|d|w|mo|mos|y|yr|yrs)\b(?=\s|$|[•·|])"
    r"|\bjust now\b",
    re.IGNORECASE,
)


def is_url_like(value: Optional[str]) -> bool:
    """Return True when `value` looks like an HTTP(S) or www URL rather than a person's name."""
    if not value:
        return False
    return bool(_URL_LIKE_RE.match(value))


def sanitize_display_name(value: Optional[str]) -> Optional[str]:
    """Strip whitespace, leading @ mention prefixes, and raw URL strings."""
    if not value:
        return None
    cleaned = " ".join(value.split()).strip()
    if not cleaned or is_url_like(cleaned):
        return None
    cleaned = cleaned.lstrip("@").strip()
    return cleaned or None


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


def extract_linkedin_activity_urn(value: Optional[str]) -> Optional[str]:
    """Extract a canonical `urn:li:activity:...` / `ugcPost` / `share` token from a URL or URN string."""
    if not value:
        return None
    decoded = unquote(value).strip()
    if not decoded:
        return None
    match = _ACTIVITY_URN_RE.search(decoded)
    if match:
        urn = match.group(1).strip()
        if urn.lower().startswith("urn:li:activity:"):
            return f"urn:li:activity:{urn.split(':', 3)[3]}"
        return urn
    slug_match = _SLUG_ACTIVITY_ID_RE.search(decoded)
    if slug_match:
        kind = slug_match.group(1).lower()
        normalized_kind = "ugcPost" if kind == "ugcpost" else kind
        return f"urn:li:{normalized_kind}:{slug_match.group(2)}"
    return None


def strip_volatile_notification_text(value: Optional[str]) -> str:
    """Remove unread badges, reaction/comment counters, and relative ages from notification card text."""
    if not value:
        return ""
    cleaned = _VOLATILE_NOTIF_PREFIX_RE.sub("", value)
    cleaned = _VOLATILE_NOTIF_COUNTS_RE.sub(" ", cleaned)
    cleaned = re.sub(r"[•·]+", " ", cleaned)
    return " ".join(cleaned.split()).strip()


def canonicalize_linkedin_notification_key(
    *,
    native_urn: Optional[str] = None,
    notification_type: str = "notification",
    target_url: Optional[str] = None,
    related_object_external_id: Optional[str] = None,
    actor_external_id: Optional[str] = None,
    actor_name: Optional[str] = None,
    summary: Optional[str] = None,
) -> str:
    """Build a deterministic, reload-stable key for a LinkedIn notification."""
    if native_urn:
        decoded_urn = unquote(native_urn).strip()
        urn_match = _NATIVE_NOTIFICATION_URN_RE.search(decoded_urn)
        if urn_match:
            return urn_match.group(1)

    norm_type = re.sub(r"[^a-z0-9_]+", "_", (notification_type or "notification").strip().lower()).strip("_") or "notification"
    actor_key = ""
    if actor_external_id and actor_external_id.strip():
        actor_key = extract_linkedin_slug(actor_external_id) or actor_external_id.strip().lower()
    elif actor_name and actor_name.strip():
        actor_key = re.sub(r"\s+", " ", actor_name.strip().lower())

    object_key = extract_linkedin_activity_urn(related_object_external_id) or extract_linkedin_activity_urn(target_url)
    if not object_key and target_url:
        thread_match = re.search(r"/messaging/thread/([^/?#]+)", unquote(target_url), re.IGNORECASE)
        if thread_match:
            thread_id = canonicalize_linkedin_thread_id(thread_match.group(1))
            if thread_id:
                object_key = f"thread:{thread_id}"

    if object_key:
        actor_slug = re.sub(r"[^a-z0-9._-]+", "-", actor_key).strip("-")[:64]
        if actor_slug:
            actor_part = actor_slug
        elif actor_key:
            actor_part = hashlib.sha256(actor_key.encode("utf-8")).hexdigest()[:12]
        else:
            actor_part = "unknown"
        return f"notif:{norm_type}:{object_key}:actor:{actor_part}"

    if target_url:
        parts = urlsplit(unquote(target_url).strip())
        if parts.path:
            cleaned_path = parts.path.rstrip("/") or "/"
            raw_sig = f"{norm_type}|{cleaned_path}|{actor_key}"
            return f"notif:{norm_type}:path:{hashlib.sha256(raw_sig.encode('utf-8')).hexdigest()[:20]}"

    stable_summary = strip_volatile_notification_text(summary).lower()
    fallback_sig = f"{norm_type}|{actor_key}|{stable_summary[:180]}"
    return f"notif:{norm_type}:sha256:{hashlib.sha256(fallback_sig.encode('utf-8')).hexdigest()[:24]}"
