from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional, Protocol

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
from kass_contracts import CanonicalChange, ChangeOperation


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
        project_id: str = "Default",
    ) -> tuple[Conversation, Optional[CanonicalChange]]: ...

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
        project_id: str = "Default",
    ) -> tuple[Conversation, Optional[CanonicalChange]]:
        key = (project_id, platform_id, "conversation", external_namespace, external_id)
        now = datetime.now(timezone.utc)
        existing_ref = self.external_refs.get(key)

        if existing_ref is None:
            conv = Conversation(
                platform_id=platform_id,
                subject=subject,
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
        if conv.subject == subject:
            return conv, None

        conv.subject = subject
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
                type=notification_type,
                related_object_type=related_object_type,
                related_object_id=related_object_id,
                created_at=effective_created_at,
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
                revision=1,
                capture_id=capture_id,
                project_id=project_id,
            )
            return notif, change

        existing_ref.last_synced_at = now
        notif = self.notifications[existing_ref.entity_id]
        if (
            notif.type == notification_type
            and notif.related_object_type == related_object_type
            and notif.related_object_id == related_object_id
        ):
            return notif, None

        notif.type = notification_type
        notif.related_object_type = related_object_type
        notif.related_object_id = related_object_id
        change = CanonicalChange(
            entity_type="Notification",
            entity_id=notif.id,
            operation=ChangeOperation.UPDATE,
            revision=2,
            capture_id=capture_id,
            project_id=project_id,
        )
        return notif, change
