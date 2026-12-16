from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional, Protocol

from urllib.parse import urlsplit

from kass_canonical import (
    Conversation,
    ConversationParticipant,
    ExternalReference,
    Mention,
    Message,
    Notification,
    PlatformConnection,
    PlatformIdentity,
)
from kass_contracts import (
    CanonicalChange,
    ChangeOperation,
    extract_linkedin_activity_urn,
    strip_volatile_notification_text,
)


def _same_notification_target(a: Optional[str], b: Optional[str]) -> bool:
    if a == b:
        return True
    if not a or not b:
        return False
    urn_a = extract_linkedin_activity_urn(a)
    urn_b = extract_linkedin_activity_urn(b)
    if urn_a and urn_b and urn_a == urn_b:
        return True
    pa, pb = urlsplit(a), urlsplit(b)
    return (pa.scheme.lower(), pa.netloc.lower(), pa.path.rstrip("/")) == (
        pb.scheme.lower(),
        pb.netloc.lower(),
        pb.path.rstrip("/"),
    )


class CanonicalRepository(Protocol):
    def upsert_connection(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        account_identity_id: str,
        project_id: str = "Default",
    ) -> PlatformConnection: ...

    def upsert_conversation(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        subject: Optional[str],
        capture_id: str,
        conversation_type: str = "direct_message",
        source_url: Optional[str] = None,
        project_id: str = "Default",
    ) -> tuple[Conversation, Optional[CanonicalChange]]: ...

    def find_conversation_id_by_external_key(
        self,
        *,
        platform_id: str,
        external_id: str,
        project_id: str = "Default",
    ) -> Optional[str]: ...

    def link_notifications_to_conversation(
        self,
        *,
        conversation_id: str,
        external_keys: list[str],
        project_id: str = "Default",
    ) -> int: ...

    def upsert_participant(self, conversation_id: str, platform_identity_id: str) -> None: ...

    def upsert_identity(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        display_name: Optional[str],
        identity_type: str = "person",
        vanity_name: Optional[str] = None,
        profile_url: Optional[str] = None,
        username: Optional[str] = None,
        project_id: str = "Default",
    ) -> PlatformIdentity: ...

    def upsert_message(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        conversation_id: str,
        author_identity_id: Optional[str],
        message_type: str,
        content: str,
        capture_id: str,
        created_at: Optional[datetime] = None,
        relative_timestamp: Optional[str] = None,
        parent_message_id: Optional[str] = None,
        project_id: str = "Default",
    ) -> tuple[Message, Optional[CanonicalChange]]: ...

    def upsert_mention(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        message_id: str,
        mentioned_identity_id: Optional[str],
        mention_text: str,
        is_explicit_link: bool,
        capture_id: str,
        created_at: Optional[datetime] = None,
        project_id: str = "Default",
    ) -> tuple[Mention, Optional[CanonicalChange]]: ...

    def upsert_notification(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        recipient_identity_id: str,
        notification_type: str,
        related_object_type: Optional[str],
        related_object_id: Optional[str],
        capture_id: str,
        actor_identity_id: Optional[str] = None,
        summary: Optional[str] = None,
        source_url: Optional[str] = None,
        target_url: Optional[str] = None,
        relative_timestamp: Optional[str] = None,
        read_at: Optional[datetime] = None,
        created_at: Optional[datetime] = None,
        project_id: str = "Default",
    ) -> tuple[Notification, Optional[CanonicalChange]]: ...

    def quarantine(
        self,
        capture_id: str,
        reason: str,
        *,
        platform_id: str = "unknown",
        source_path: Optional[str] = None,
        project_id: str = "Default",
    ) -> None: ...


class InMemoryCanonicalRepository:
    """In-memory canonical store enforcing ExternalReference uniqueness per project."""

    def __init__(self) -> None:
        self.external_refs: dict[tuple[str, str, str, str, str], ExternalReference] = {}
        self.connections: dict[str, PlatformConnection] = {}
        self.conversations: dict[str, Conversation] = {}
        self.participants: set[tuple[str, str]] = set()
        self.identities: dict[str, PlatformIdentity] = {}
        self.messages: dict[str, Message] = {}
        self.mentions: dict[str, Mention] = {}
        self.notifications: dict[str, Notification] = {}
        self.quarantined_captures: list[tuple[str, str]] = []

    def quarantine(
        self,
        capture_id: str,
        reason: str,
        *,
        platform_id: str = "unknown",
        source_path: Optional[str] = None,
        project_id: str = "Default",
    ) -> None:
        self.quarantined_captures.append((capture_id, reason))

    def upsert_connection(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        account_identity_id: str,
        project_id: str = "Default",
    ) -> PlatformConnection:
        key = (project_id, platform_id, "connection", external_namespace, external_id)
        now = datetime.now(timezone.utc)
        existing_ref = self.external_refs.get(key)
        if existing_ref is None:
            conn = PlatformConnection(
                platform_id=platform_id,
                account_identity_id=account_identity_id,
                credential_ref="",
                project_id=project_id,
            )
            self.connections[conn.id] = conn
            self.external_refs[key] = ExternalReference(
                entity_type="PlatformConnection",
                entity_id=conn.id,
                platform_id=platform_id,
                external_type="connection",
                external_namespace=external_namespace,
                external_id=external_id,
                project_id=project_id,
                last_synced_at=now,
            )
            return conn
        existing_ref.last_synced_at = now
        return self.connections[existing_ref.entity_id]

    def upsert_conversation(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        subject: Optional[str],
        capture_id: str,
        conversation_type: str = "direct_message",
        source_url: Optional[str] = None,
        project_id: str = "Default",
    ) -> tuple[Conversation, Optional[CanonicalChange]]:
        key = (project_id, platform_id, "conversation", external_namespace, external_id)
        now = datetime.now(timezone.utc)
        existing_ref = self.external_refs.get(key)

        if existing_ref is None:
            conv = Conversation(
                platform_id=platform_id,
                subject=subject,
                conversation_type=conversation_type,
                source_url=source_url,
                created_at=now,
                updated_at=now,
                project_id=project_id,
            )
            self.conversations[conv.id] = conv
            self.external_refs[key] = ExternalReference(
                entity_type="Conversation",
                entity_id=conv.id,
                platform_id=platform_id,
                external_type="conversation",
                external_namespace=external_namespace,
                external_id=external_id,
                project_id=project_id,
                last_synced_at=now,
            )
            change = CanonicalChange(
                entity_type="Conversation",
                entity_id=conv.id,
                operation=ChangeOperation.CREATE,
                revision=conv.revision,
                capture_id=capture_id,
                project_id=project_id,
            )
            return conv, change

        existing_ref.last_synced_at = now
        conv = self.conversations[existing_ref.entity_id]
        next_subject = subject if subject is not None else conv.subject
        next_type = conversation_type or conv.conversation_type
        next_url = source_url if source_url is not None else conv.source_url
        if (
            conv.subject == next_subject
            and conv.conversation_type == next_type
            and conv.source_url == next_url
        ):
            return conv, None

        conv.subject = next_subject
        conv.conversation_type = next_type
        conv.source_url = next_url
        conv.updated_at = now
        conv.revision += 1
        change = CanonicalChange(
            entity_type="Conversation",
            entity_id=conv.id,
            operation=ChangeOperation.UPDATE,
            revision=conv.revision,
            capture_id=capture_id,
            project_id=project_id,
        )
        return conv, change

    def find_conversation_id_by_external_key(
        self,
        *,
        platform_id: str,
        external_id: str,
        project_id: str = "Default",
    ) -> Optional[str]:
        if not external_id:
            return None
        for ns in ("linkedin:post", "linkedin:thread", "linkedin:urn", "linkedin:global"):
            ref = self.external_refs.get((project_id, platform_id, "conversation", ns, external_id))
            if ref is not None:
                return ref.entity_id
        for (p_id, plat_id, ex_type, _ns, ex_id), ref in self.external_refs.items():
            if p_id == project_id and plat_id == platform_id and ex_type == "conversation" and ex_id == external_id:
                return ref.entity_id
        return None

    def link_notifications_to_conversation(
        self,
        *,
        conversation_id: str,
        external_keys: list[str],
        project_id: str = "Default",
    ) -> int:
        key_set = {k for k in external_keys if k}
        if not key_set:
            return 0
        updated = 0
        for notif in self.notifications.values():
            if (
                notif.project_id == project_id
                and notif.related_object_type == "Conversation"
                and notif.related_object_id in key_set
                and notif.related_object_id != conversation_id
            ):
                notif.related_object_id = conversation_id
                notif.revision += 1
                notif.updated_at = datetime.now(timezone.utc)
                updated += 1
        return updated

    def upsert_participant(self, conversation_id: str, platform_identity_id: str) -> None:
        self.participants.add((conversation_id, platform_identity_id))

    def upsert_identity(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        display_name: Optional[str],
        identity_type: str = "person",
        vanity_name: Optional[str] = None,
        profile_url: Optional[str] = None,
        username: Optional[str] = None,
        project_id: str = "Default",
    ) -> PlatformIdentity:
        key = (project_id, platform_id, "identity", external_namespace, external_id)
        now = datetime.now(timezone.utc)
        existing_ref = self.external_refs.get(key)

        if existing_ref is None:
            identity = PlatformIdentity(
                platform_id=platform_id,
                person_id=None,
                username=username,
                vanity_name=vanity_name,
                display_name=display_name,
                profile_url=profile_url,
                identity_type=identity_type,
                project_id=project_id,
            )
            self.identities[identity.id] = identity
            self.external_refs[key] = ExternalReference(
                entity_type="PlatformIdentity",
                entity_id=identity.id,
                platform_id=platform_id,
                external_type="identity",
                external_namespace=external_namespace,
                external_id=external_id,
                project_id=project_id,
                last_synced_at=now,
            )
            return identity

        existing_ref.last_synced_at = now
        identity = self.identities[existing_ref.entity_id]
        if display_name is not None and identity.display_name != display_name:
            identity.display_name = display_name
        if vanity_name is not None and identity.vanity_name != vanity_name:
            identity.vanity_name = vanity_name
        if profile_url is not None and identity.profile_url != profile_url:
            identity.profile_url = profile_url
        if identity.identity_type == "unknown" and identity_type != "unknown":
            identity.identity_type = identity_type
        return identity

    def upsert_message(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        conversation_id: str,
        author_identity_id: Optional[str],
        message_type: str,
        content: str,
        capture_id: str,
        created_at: Optional[datetime] = None,
        relative_timestamp: Optional[str] = None,
        parent_message_id: Optional[str] = None,
        project_id: str = "Default",
    ) -> tuple[Message, Optional[CanonicalChange]]:
        key = (project_id, platform_id, "message", external_namespace, external_id)
        now = datetime.now(timezone.utc)
        effective_created_at = created_at or now
        existing_ref = self.external_refs.get(key)

        if existing_ref is None:
            msg = Message(
                type=message_type,
                content=content,
                conversation_id=conversation_id,
                author_identity_id=author_identity_id,
                parent_message_id=parent_message_id,
                created_at=effective_created_at,
                updated_at=now,
                project_id=project_id,
            )
            self.messages[msg.id] = msg
            self.external_refs[key] = ExternalReference(
                entity_type="Message",
                entity_id=msg.id,
                platform_id=platform_id,
                external_type="message",
                external_namespace=external_namespace,
                external_id=external_id,
                project_id=project_id,
                last_synced_at=now,
            )
            change = CanonicalChange(
                entity_type="Message",
                entity_id=msg.id,
                operation=ChangeOperation.CREATE,
                revision=msg.revision,
                capture_id=capture_id,
                project_id=project_id,
            )
            return msg, change

        existing_ref.last_synced_at = now
        msg = self.messages[existing_ref.entity_id]
        next_conv_id = conversation_id or msg.conversation_id
        if (
            msg.conversation_id == next_conv_id
            and msg.content == content
            and msg.type == message_type
            and msg.author_identity_id == author_identity_id
        ):
            return msg, None

        msg.conversation_id = next_conv_id
        msg.content = content
        msg.type = message_type
        msg.author_identity_id = author_identity_id
        msg.updated_at = now
        msg.revision += 1
        change = CanonicalChange(
            entity_type="Message",
            entity_id=msg.id,
            operation=ChangeOperation.UPDATE,
            revision=msg.revision,
            capture_id=capture_id,
            project_id=project_id,
        )
        return msg, change

    def upsert_mention(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        message_id: str,
        mentioned_identity_id: Optional[str],
        mention_text: str,
        is_explicit_link: bool,
        capture_id: str,
        created_at: Optional[datetime] = None,
        project_id: str = "Default",
    ) -> tuple[Mention, Optional[CanonicalChange]]:
        key = (project_id, platform_id, "mention", external_namespace, external_id)
        now = datetime.now(timezone.utc)
        effective_created_at = created_at or now
        existing_ref = self.external_refs.get(key)

        if existing_ref is None:
            mention = Mention(
                message_id=message_id,
                mentioned_identity_id=mentioned_identity_id,
                mention_text=mention_text,
                is_explicit_link=is_explicit_link,
                created_at=effective_created_at,
                project_id=project_id,
            )
            self.mentions[mention.id] = mention
            self.external_refs[key] = ExternalReference(
                entity_type="Mention",
                entity_id=mention.id,
                platform_id=platform_id,
                external_type="mention",
                external_namespace=external_namespace,
                external_id=external_id,
                project_id=project_id,
                last_synced_at=now,
            )
            change = CanonicalChange(
                entity_type="Mention",
                entity_id=mention.id,
                operation=ChangeOperation.CREATE,
                revision=1,
                capture_id=capture_id,
                project_id=project_id,
            )
            return mention, change

        existing_ref.last_synced_at = now
        mention = self.mentions[existing_ref.entity_id]
        if (
            mention.mentioned_identity_id == mentioned_identity_id
            and mention.mention_text == mention_text
        ):
            return mention, None

        mention.mentioned_identity_id = mentioned_identity_id
        mention.mention_text = mention_text
        change = CanonicalChange(
            entity_type="Mention",
            entity_id=mention.id,
            operation=ChangeOperation.UPDATE,
            revision=2,
            capture_id=capture_id,
            project_id=project_id,
        )
        return mention, change

    def upsert_notification(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        recipient_identity_id: str,
        notification_type: str,
        related_object_type: Optional[str],
        related_object_id: Optional[str],
        capture_id: str,
        actor_identity_id: Optional[str] = None,
        summary: Optional[str] = None,
        source_url: Optional[str] = None,
        target_url: Optional[str] = None,
        relative_timestamp: Optional[str] = None,
        read_at: Optional[datetime] = None,
        created_at: Optional[datetime] = None,
        project_id: str = "Default",
    ) -> tuple[Notification, Optional[CanonicalChange]]:
        key = (project_id, platform_id, "notification", external_namespace, external_id)
        now = datetime.now(timezone.utc)
        effective_created_at = created_at or now
        existing_ref = self.external_refs.get(key)

        if existing_ref is None:
            notif = Notification(
                recipient_identity_id=recipient_identity_id,
                actor_identity_id=actor_identity_id,
                type=notification_type,
                related_object_type=related_object_type,
                related_object_id=related_object_id,
                summary=summary,
                source_url=source_url,
                target_url=target_url,
                relative_timestamp=relative_timestamp,
                created_at=effective_created_at,
                updated_at=now,
                read_at=read_at,
                revision=1,
                project_id=project_id,
            )
            self.notifications[notif.id] = notif
            self.external_refs[key] = ExternalReference(
                entity_type="Notification",
                entity_id=notif.id,
                platform_id=platform_id,
                external_type="notification",
                external_namespace=external_namespace,
                external_id=external_id,
                project_id=project_id,
                last_synced_at=now,
            )
            change = CanonicalChange(
                entity_type="Notification",
                entity_id=notif.id,
                operation=ChangeOperation.CREATE,
                revision=notif.revision,
                capture_id=capture_id,
                project_id=project_id,
            )
            return notif, change

        existing_ref.last_synced_at = now
        notif = self.notifications[existing_ref.entity_id]
        next_actor = actor_identity_id if actor_identity_id is not None else notif.actor_identity_id
        next_rel_obj_type = related_object_type if related_object_type is not None else notif.related_object_type
        next_rel_obj_id = related_object_id if related_object_id is not None else notif.related_object_id
        next_summary = summary if summary is not None else notif.summary
        next_source_url = source_url if source_url is not None else notif.source_url
        next_target_url = target_url if target_url is not None else notif.target_url
        next_rel_ts = relative_timestamp if relative_timestamp is not None else notif.relative_timestamp
        next_read_at = notif.read_at if notif.read_at is not None else read_at

        if (
            notif.type == notification_type
            and notif.actor_identity_id == next_actor
            and notif.related_object_type == next_rel_obj_type
            and notif.related_object_id == next_rel_obj_id
            and strip_volatile_notification_text(notif.summary)
            == strip_volatile_notification_text(next_summary)
            and notif.source_url == next_source_url
            and _same_notification_target(notif.target_url, next_target_url)
            and notif.read_at == next_read_at
        ):
            return notif, None

        notif.type = notification_type
        notif.actor_identity_id = next_actor
        notif.related_object_type = next_rel_obj_type
        notif.related_object_id = next_rel_obj_id
        notif.summary = next_summary
        notif.source_url = next_source_url
        notif.target_url = next_target_url
        notif.relative_timestamp = next_rel_ts
        notif.read_at = next_read_at
        notif.updated_at = now
        notif.revision += 1
        change = CanonicalChange(
            entity_type="Notification",
            entity_id=notif.id,
            operation=ChangeOperation.UPDATE,
            revision=notif.revision,
            capture_id=capture_id,
            project_id=project_id,
        )
        return notif, change
