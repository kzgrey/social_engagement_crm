from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from kass_contracts import AssignmentSource


CONVERSATION_ENRICHMENT_PIPELINE = "conversation_enrichment"
PERSON_RESOLUTION_PIPELINE = "person_resolution"

DEFAULT_INTENTS: tuple[tuple[str, str, str], ...] = (
    (
        "speaking_request",
        "Speaking request",
        "Inquiries about keynotes, panels, conferences, or speaking appearances.",
    ),
    (
        "fan_mail",
        "Fan mail",
        "Appreciation, praise, or reader/listener feedback without a commercial ask.",
    ),
    (
        "advisory_request",
        "Advisory request",
        "Requests for strategic advice, advisor/board roles, or mentoring.",
    ),
    (
        "testimonial",
        "Testimonial",
        "Positive endorsement or quote about a talk, book, or collaboration.",
    ),
    (
        "business_opportunity",
        "Business opportunity",
        "Commercial partnerships, investments, consulting, or revenue proposals.",
    ),
    (
        "post_event_engagement",
        "Post-event engagement",
        "Follow-ups referencing a recent event, conference, or talk.",
    ),
    (
        "media_request",
        "Media or interview request",
        "Podcasts, press, interviews, articles, or video features.",
    ),
    (
        "general_networking",
        "General networking",
        "Warm introductions, catch-ups, or general relationship building.",
    ),
    (
        "other_review",
        "Other or requires review",
        "Ambiguous or multi-topic outreach needing staff triage.",
    ),
)


@dataclass(frozen=True)
class ConversationParticipantRecord:
    identity_id: str
    person_id: Optional[str] = None
    display_name: Optional[str] = None
    vanity_name: Optional[str] = None
    profile_url: Optional[str] = None
    identity_type: str = "person"


@dataclass(frozen=True)
class ConversationMessageRecord:
    id: str
    content: str
    author_identity_id: Optional[str] = None
    author_display_name: Optional[str] = None
    author_vanity_name: Optional[str] = None
    author_profile_url: Optional[str] = None
    author_identity_type: str = "person"
    relative_timestamp: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


@dataclass
class ConversationContext:
    conversation_id: str
    project_id: str
    platform_id: str
    subject: Optional[str]
    revision: int
    updated_at: datetime
    participants: list[ConversationParticipantRecord] = field(default_factory=list)
    messages: list[ConversationMessageRecord] = field(default_factory=list)

    @property
    def latest_source_updated_at(self) -> datetime:
        latest = self.updated_at
        for msg in self.messages:
            if msg.updated_at and msg.updated_at > latest:
                latest = msg.updated_at
        return latest

    def format_transcript(self, max_chars: int = 12000) -> str:
        lines: list[str] = []
        if self.subject:
            lines.append(f"Subject: {self.subject}")
        if self.participants:
            names = [
                p.display_name or p.vanity_name or p.identity_id
                for p in self.participants
            ]
            lines.append(f"Participants: {', '.join(names)}")
        for msg in self.messages:
            author = (
                msg.author_display_name
                or msg.author_vanity_name
                or msg.author_identity_id
                or "Unknown"
            )
            ts = f" [{msg.relative_timestamp}]" if msg.relative_timestamp else ""
            lines.append(f"{author}{ts}: {msg.content}")
        text = "\n".join(lines).strip()
        if len(text) > max_chars:
            return text[-max_chars:]
        return text


@dataclass(frozen=True)
class UnresolvedIdentity:
    identity_id: str
    project_id: str
    platform_id: str
    person_id: Optional[str] = None
    identity_type: str = "person"
    username: Optional[str] = None
    vanity_name: Optional[str] = None
    display_name: Optional[str] = None
    profile_url: Optional[str] = None
    external_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class IntentMatch:
    intent_id: str
    confidence: Optional[float] = None
    evidence: Optional[str] = None


@dataclass(frozen=True)
class SpamAssessmentResult:
    is_spam: bool
    confidence: Optional[float] = None
    reason: Optional[str] = None


@dataclass(frozen=True)
class IntentClassificationResult:
    intents: list[IntentMatch]
    spam: SpamAssessmentResult
    assignment_source: AssignmentSource
    model_or_rule_version: str


@dataclass(frozen=True)
class EventCorrelationMatch:
    name: str
    organization: Optional[str] = None
    location: Optional[str] = None
    confidence: Optional[float] = None
    evidence: Optional[str] = None


@dataclass(frozen=True)
class EventCorrelationResult:
    events: list[EventCorrelationMatch]
    assignment_source: AssignmentSource
    model_or_rule_version: str


@dataclass(frozen=True)
class ReplySuggestionResult:
    draft_text: str
    rationale: Optional[str]
    assignment_source: AssignmentSource
    model_or_rule_version: str


@dataclass
class EnrichmentScanSummary:
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    completed_at: Optional[datetime] = None
    identities_found: int = 0
    identities_resolved: int = 0
    identities_failed: int = 0
    conversations_found: int = 0
    conversations_enriched: int = 0
    conversations_failed: int = 0
    changes_emitted: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["started_at"] = self.started_at.isoformat()
        payload["completed_at"] = (
            self.completed_at.isoformat() if self.completed_at else None
        )
        return payload
