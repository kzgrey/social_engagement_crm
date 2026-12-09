from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional, Protocol

from kass_canonical import Conversation, ExternalReference, Message, PlatformIdentity
from kass_contracts import CanonicalChange, ChangeOperation


class CanonicalRepository(Protocol):
    def upsert_conversation(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        subject: Optional[str],
        capture_id: str,
    ) -> tuple[Conversation, Optional[CanonicalChange]]: ...

    def upsert_identity(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        display_name: Optional[str],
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
    ) -> tuple[Message, Optional[CanonicalChange]]: ...


class InMemoryCanonicalRepository:
    """In-memory canonical store enforcing ExternalReference uniqueness and idempotency."""

    def __init__(self) -> None:
        self.external_refs: dict[tuple[str, str, str, str], ExternalReference] = {}
        self.conversations: dict[str, Conversation] = {}
        self.identities: dict[str, PlatformIdentity] = {}
        self.messages: dict[str, Message] = {}
        self.quarantined_captures: list[tuple[str, str]] = []

    def quarantine(self, capture_id: str, reason: str) -> None:
        self.quarantined_captures.append((capture_id, reason))

    def upsert_conversation(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        subject: Optional[str],
        capture_id: str,
    ) -> tuple[Conversation, Optional[CanonicalChange]]:
        key = (platform_id, "conversation", external_namespace, external_id)
        now = datetime.now(timezone.utc)
        existing_ref = self.external_refs.get(key)

        if existing_ref is None:
            conv = Conversation(
                platform_id=platform_id,
                subject=subject,
                created_at=now,
                updated_at=now,
            )
            self.conversations[conv.id] = conv
            self.external_refs[key] = ExternalReference(
                entity_type="Conversation",
                entity_id=conv.id,
                platform_id=platform_id,
                external_type="conversation",
                external_namespace=external_namespace,
                external_id=external_id,
                last_synced_at=now,
            )
            change = CanonicalChange(
                entity_type="Conversation",
                entity_id=conv.id,
                operation=ChangeOperation.CREATE,
                revision=conv.revision,
                capture_id=capture_id,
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
        )
        return conv, change

    def upsert_identity(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        display_name: Optional[str],
    ) -> PlatformIdentity:
        key = (platform_id, "identity", external_namespace, external_id)
        now = datetime.now(timezone.utc)
        existing_ref = self.external_refs.get(key)

        if existing_ref is None:
            identity = PlatformIdentity(
                platform_id=platform_id,
                person_id=None,
                display_name=display_name,
            )
            self.identities[identity.id] = identity
            self.external_refs[key] = ExternalReference(
                entity_type="PlatformIdentity",
                entity_id=identity.id,
                platform_id=platform_id,
                external_type="identity",
                external_namespace=external_namespace,
                external_id=external_id,
                last_synced_at=now,
            )
            return identity

        existing_ref.last_synced_at = now
        identity = self.identities[existing_ref.entity_id]
        if display_name is not None and identity.display_name != display_name:
            identity.display_name = display_name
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
    ) -> tuple[Message, Optional[CanonicalChange]]:
        key = (platform_id, "message", external_namespace, external_id)
        now = datetime.now(timezone.utc)
        existing_ref = self.external_refs.get(key)

        if existing_ref is None:
            msg = Message(
                type=message_type,
                content=content,
                conversation_id=conversation_id,
                author_identity_id=author_identity_id,
                created_at=now,
                updated_at=now,
            )
            self.messages[msg.id] = msg
            self.external_refs[key] = ExternalReference(
                entity_type="Message",
                entity_id=msg.id,
                platform_id=platform_id,
                external_type="message",
                external_namespace=external_namespace,
                external_id=external_id,
                last_synced_at=now,
            )
            change = CanonicalChange(
                entity_type="Message",
                entity_id=msg.id,
                operation=ChangeOperation.CREATE,
                revision=msg.revision,
                capture_id=capture_id,
            )
            return msg, change

        existing_ref.last_synced_at = now
        msg = self.messages[existing_ref.entity_id]
        if (
            msg.content == content
            and msg.type == message_type
            and msg.author_identity_id == author_identity_id
        ):
            return msg, None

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
        )
        return msg, change
