from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Optional, Protocol

from kass_contracts import RawCapture


@dataclass(frozen=True)
class NormalizedPlatformMetadata:
    platform_id: str
    application_urn: Optional[str] = None
    app_id: Optional[str] = None
    service_name: Optional[str] = None


@dataclass(frozen=True)
class NormalizedConnection:
    platform_id: str
    external_id: str
    external_namespace: str
    viewer_profile_id: Optional[str] = None
    current_user_non_iterable_profile_id: Optional[str] = None
    account_identity_external_id: Optional[str] = None


@dataclass(frozen=True)
class NormalizedIdentity:
    external_id: str
    external_namespace: str
    identity_type: str = "person"  # "person" | "organization" | "unknown"
    native_profile_id: Optional[str] = None
    entity_urn: Optional[str] = None
    vanity_name: Optional[str] = None
    display_name: Optional[str] = None
    profile_url: Optional[str] = None
    image_url: Optional[str] = None
    description: Optional[str] = None


@dataclass(frozen=True)
class NormalizedPerson:
    name: str
    identity_external_id: str
    identity_namespace: str


@dataclass(frozen=True)
class NormalizedAttachment:
    kind: str
    title: Optional[str] = None
    url: Optional[str] = None
    image_url: Optional[str] = None


@dataclass(frozen=True)
class NormalizedMention:
    external_id: str
    external_namespace: str
    message_external_id: str
    mention_text: str
    is_explicit_link: bool = True
    action_type: Optional[str] = None
    target_identity_external_id: Optional[str] = None
    target_identity_namespace: Optional[str] = None
    target_url: Optional[str] = None


@dataclass(frozen=True)
class NormalizedMessage:
    external_id: str
    external_namespace: str
    content: str
    message_type: str = "direct_message"
    conversation_external_id: Optional[str] = None
    author_external_id: Optional[str] = None
    author_namespace: str = "linkedin:id"
    author_display_name: Optional[str] = None
    parent_external_id: Optional[str] = None
    root_urn: Optional[str] = None
    post_slug_url: Optional[str] = None
    activity_urn: Optional[str] = None
    activity_id: Optional[str] = None
    update_urn: Optional[str] = None
    thread_urn: Optional[str] = None
    created_at: Optional[str] = None
    relative_timestamp: Optional[str] = None
    attachments: tuple[NormalizedAttachment, ...] = ()
    mentions: tuple[NormalizedMention, ...] = ()


@dataclass(frozen=True)
class NormalizedConversation:
    external_id: str
    external_namespace: str
    subject: Optional[str]
    conversation_type: str = "direct_message"
    source_url: Optional[str] = None
    thread_urn: Optional[str] = None
    activity_id: Optional[str] = None
    root_urn: Optional[str] = None
    post_slug_url: Optional[str] = None
    participant_external_ids: tuple[str, ...] = ()
    messages: tuple[NormalizedMessage, ...] = ()


@dataclass(frozen=True)
class NormalizedNotification:
    external_id: str
    external_namespace: str
    recipient_external_id: str
    recipient_namespace: str
    notification_type: str
    related_object_type: Optional[str] = None
    related_object_external_id: Optional[str] = None
    read_at: Optional[str] = None
    actor_external_id: Optional[str] = None
    actor_namespace: Optional[str] = None
    actor_display_name: Optional[str] = None
    summary: Optional[str] = None
    source_url: Optional[str] = None
    target_url: Optional[str] = None
    relative_timestamp: Optional[str] = None
    created_at: Optional[str] = None
    is_read: Optional[bool] = None


@dataclass(frozen=True)
class NormalizedBundle:
    platform: NormalizedPlatformMetadata
    connections: tuple[NormalizedConnection, ...] = ()
    identities: tuple[NormalizedIdentity, ...] = ()
    people: tuple[NormalizedPerson, ...] = ()
    conversations: tuple[NormalizedConversation, ...] = ()
    mentions: tuple[NormalizedMention, ...] = ()
    notifications: tuple[NormalizedNotification, ...] = ()
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class PlatformNormalizer(Protocol):
    platform_id: str

    def normalize(self, capture: RawCapture) -> NormalizedBundle: ...
