from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional
import uuid


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _new_id() -> str:
    return str(uuid.uuid4())


@dataclass
class Platform:
    name: str
    type: str
    id: str = field(default_factory=_new_id)


@dataclass
class PlatformConnection:
    platform_id: str
    account_identity_id: str
    credential_ref: str
    project_id: str = "Default"
    id: str = field(default_factory=_new_id)


@dataclass
class Person:
    name: str
    project_id: str = "Default"
    id: str = field(default_factory=_new_id)


@dataclass
class PlatformIdentity:
    platform_id: str
    person_id: Optional[str] = None
    username: Optional[str] = None
    vanity_name: Optional[str] = None
    display_name: Optional[str] = None
    profile_url: Optional[str] = None
    identity_type: str = "person"
    project_id: str = "Default"
    id: str = field(default_factory=_new_id)


@dataclass
class Conversation:
    platform_id: str
    subject: Optional[str] = None
    conversation_type: str = "direct_message"
    source_url: Optional[str] = None
    created_at: datetime = field(default_factory=_utc_now)
    updated_at: datetime = field(default_factory=_utc_now)
    revision: int = 1
    project_id: str = "Default"
    id: str = field(default_factory=_new_id)


@dataclass(frozen=True)
class ConversationParticipant:
    conversation_id: str
    platform_identity_id: str


@dataclass
class Message:
    type: str
    content: str
    conversation_id: Optional[str] = None
    author_identity_id: Optional[str] = None
    parent_message_id: Optional[str] = None
    created_at: datetime = field(default_factory=_utc_now)
    updated_at: datetime = field(default_factory=_utc_now)
    revision: int = 1
    project_id: str = "Default"
    id: str = field(default_factory=_new_id)


@dataclass
class Mention:
    message_id: str
    mentioned_identity_id: Optional[str] = None
    mention_text: Optional[str] = None
    is_explicit_link: bool = True
    created_at: datetime = field(default_factory=_utc_now)
    project_id: str = "Default"
    id: str = field(default_factory=_new_id)


@dataclass
class Notification:
    recipient_identity_id: str
    type: str
    actor_identity_id: Optional[str] = None
    related_object_type: Optional[str] = None
    related_object_id: Optional[str] = None
    summary: Optional[str] = None
    source_url: Optional[str] = None
    target_url: Optional[str] = None
    relative_timestamp: Optional[str] = None
    created_at: datetime = field(default_factory=_utc_now)
    updated_at: datetime = field(default_factory=_utc_now)
    read_at: Optional[datetime] = None
    revision: int = 1
    project_id: str = "Default"
    id: str = field(default_factory=_new_id)


@dataclass
class NotificationIntent:
    notification_id: str
    intent_id: str
    assignment_source: str
    assigned_at: datetime = field(default_factory=_utc_now)
    confidence: Optional[float] = None
    evidence: Optional[str] = None
    llm_description: Optional[str] = None


@dataclass
class NotificationAssessment:
    """Orthogonal meta-assessment for a notification (spam + action ownership)."""

    notification_id: str
    is_spam: bool = False
    spam_confidence: Optional[float] = None
    spam_reason: Optional[str] = None
    spam_assignment_source: str = "rule"
    action_owner: str = "none"
    action_status: str = "no_action"
    action_summary: Optional[str] = None
    project_id: str = "Default"
    assessed_at: datetime = field(default_factory=_utc_now)


@dataclass
class Event:
    name: str
    organization: Optional[str] = None
    location: Optional[str] = None
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    id: str = field(default_factory=_new_id)


@dataclass
class Intent:
    name: str
    description: str = ""
    enabled: bool = True
    id: str = field(default_factory=_new_id)


@dataclass
class ConversationIntent:
    conversation_id: str
    intent_id: str
    assignment_source: str
    assigned_at: datetime = field(default_factory=_utc_now)
    confidence: Optional[float] = None
    evidence: Optional[str] = None
    llm_description: Optional[str] = None


@dataclass
class ConversationEvent:
    conversation_id: str
    event_id: str
    assignment_source: Optional[str] = None
    confidence: Optional[float] = None
    evidence: Optional[str] = None


@dataclass
class ConversationAssessment:
    """Orthogonal meta-assessment for a conversation (e.g., spam/unsolicited check)."""

    conversation_id: str
    is_spam: bool = False
    spam_confidence: Optional[float] = None
    spam_reason: Optional[str] = None
    spam_assignment_source: str = "rule"
    project_id: str = "Default"
    assessed_at: datetime = field(default_factory=_utc_now)


@dataclass
class ReplySuggestion:
    """Suggested response draft generated without sending outbound messages."""

    conversation_id: str
    draft_text: str
    assignment_source: str = "rule"
    rationale: Optional[str] = None
    status: str = "draft"
    project_id: str = "Default"
    id: str = field(default_factory=_new_id)
    created_at: datetime = field(default_factory=_utc_now)
