from __future__ import annotations

import re
from typing import Optional

from kass_contracts import AssignmentSource
from kass_enricher.models import (
    ConversationContext,
    EventCorrelationMatch,
    EventCorrelationResult,
)
from kass_enricher.openai_client import OpenAIConversationAnalysis


EVENT_CORRELATOR_VERSION = "event-rules-v1"

_EVENT_NAME_RE = re.compile(
    r"\b([A-Z][A-Za-z0-9&'\-]+(?:\s+[A-Z0-9][A-Za-z0-9&'\-]+){0,5}\s+"
    r"(?:Conference|Summit|Forum|Symposium|Expo|Festival|Annual\s+Meeting|Keynote))\b"
)

_EDITION_SUFFIX_RE = re.compile(
    r"(?:,\s*|\s+-\s+|\s+)(?:\d+(?:st|nd|rd|th)\s+edition|edition\s+\d+|(?:19|20)\d{2})\s*$",
    re.IGNORECASE,
)
_POSSESSIVE_ORG_RE = re.compile(r"^([A-Z][A-Za-z0-9&\.\-]{1,40})['’]s\s+(.+)$")
_GENERIC_EVENT_SUFFIX_RE = re.compile(
    r"\s+(?:annual\s+meeting|conference|summit|forum|symposium|expo|festival|event)\s*$",
    re.IGNORECASE,
)


def normalize_event_name(
    raw_name: str, organization: Optional[str] = None
) -> tuple[str, str, Optional[str]]:
    """Return (canonical_display_name, normalized_lookup_key, resolved_organization)."""
    display = " ".join((raw_name or "").split()).strip(" ,.-")
    resolved_org = " ".join((organization or "").split()).strip() or None
    if not display:
        return "", "", resolved_org

    # Strip trailing edition / year qualifiers (e.g. "Digital Now, 6th edition" -> "Digital Now")
    prev = None
    while prev != display:
        prev = display
        display = _EDITION_SUFFIX_RE.sub("", display).strip(" ,.-")

    # Strip leading possessive sponsor prefix (e.g. "Pattern's Accelerate conference")
    poss = _POSSESSIVE_ORG_RE.match(display)
    if poss:
        if resolved_org is None:
            resolved_org = poss.group(1).strip()
        display = poss.group(2).strip()

    key = display.lower()
    stripped_key = _GENERIC_EVENT_SUFFIX_RE.sub("", key).strip()
    if len(stripped_key) >= 3:
        key = stripped_key
    key = re.sub(r"[^a-z0-9]+", " ", key).strip()
    return display, key, resolved_org


class EventCorrelator:
    """Identifies speaking engagements and events referenced in a conversation."""

    def correlate(
        self,
        ctx: ConversationContext,
        *,
        ai_analysis: Optional[OpenAIConversationAnalysis] = None,
    ) -> EventCorrelationResult:
        if ai_analysis is not None:
            canonical_events: list[EventCorrelationMatch] = []
            seen_keys: set[str] = set()
            for ev in ai_analysis.events:
                canon_name, norm_key, resolved_org = normalize_event_name(
                    ev.name, ev.organization
                )
                if not canon_name or not norm_key or norm_key in seen_keys:
                    continue
                seen_keys.add(norm_key)
                canonical_events.append(
                    EventCorrelationMatch(
                        name=canon_name,
                        organization=resolved_org,
                        location=ev.location,
                        confidence=ev.confidence,
                        evidence=ev.evidence,
                    )
                )
            return EventCorrelationResult(
                events=canonical_events,
                assignment_source=AssignmentSource.AI,
                model_or_rule_version=f"openai:{ai_analysis.model}",
            )

        transcript = ctx.format_transcript()
        seen: set[str] = set()
        matches: list[EventCorrelationMatch] = []

        for m in _EVENT_NAME_RE.finditer(transcript):
            name = " ".join(m.group(1).split())
            lowered = name.lower()
            if lowered in seen:
                continue
            seen.add(lowered)
            matches.append(
                EventCorrelationMatch(
                    name=name,
                    confidence=0.75,
                    evidence=f"Mentioned event phrase '{name}'",
                )
            )

        return EventCorrelationResult(
            events=matches,
            assignment_source=AssignmentSource.RULE,
            model_or_rule_version=EVENT_CORRELATOR_VERSION,
        )
