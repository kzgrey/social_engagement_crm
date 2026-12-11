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


class EventCorrelator:
    """Identifies speaking engagements and events referenced in a conversation."""

    def correlate(
        self,
        ctx: ConversationContext,
        *,
        ai_analysis: Optional[OpenAIConversationAnalysis] = None,
    ) -> EventCorrelationResult:
        if ai_analysis is not None:
            return EventCorrelationResult(
                events=ai_analysis.events,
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
