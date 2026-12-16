from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from kass_contracts import CanonicalChange, RawCapture
from kass_ingestor.normalizers import LinkedInNormalizer, PlatformNormalizer
from kass_ingestor.repository import CanonicalRepository


def _parse_optional_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


@dataclass(frozen=True)
class IngestionResult:
    capture_id: str
    changes: tuple[CanonicalChange, ...]
    quarantined: bool = False
    quarantine_reason: str | None = None


class IngestorService:
    """Normalizes RawCapture envelopes into canonical entities and emits CanonicalChange events."""

    def __init__(
        self,
        repository: CanonicalRepository,
        normalizers: dict[str, PlatformNormalizer] | None = None,
    ) -> None:
        self.repository = repository
        self.normalizers: dict[str, PlatformNormalizer] = normalizers or {
            "linkedin": LinkedInNormalizer(),
        }

    def ingest(self, capture: RawCapture) -> IngestionResult:
        project_id = capture.project_id or "Default"
        normalizer = self.normalizers.get(capture.platform_id)
        if normalizer is None:
            reason = f"No normalizer registered for platform '{capture.platform_id}'"
            self.repository.quarantine(
                capture.capture_id, reason, platform_id=capture.platform_id, project_id=project_id
            )
            return IngestionResult(
                capture_id=capture.capture_id,
                changes=(),
                quarantined=True,
                quarantine_reason=reason,
            )

        try:
            bundle = normalizer.normalize(capture)
        except ValueError as exc:
            reason = str(exc)
            self.repository.quarantine(
                capture.capture_id, reason, platform_id=capture.platform_id, project_id=project_id
            )
            return IngestionResult(
                capture_id=capture.capture_id,
                changes=(),
                quarantined=True,
                quarantine_reason=reason,
            )

        changes: list[CanonicalChange] = []
        identity_map: dict[tuple[str, str], str] = {}
        identity_by_ext_id: dict[str, str] = {}

        for norm_id in bundle.identities:
            persisted_id = self.repository.upsert_identity(
                platform_id=capture.platform_id,
                external_namespace=norm_id.external_namespace,
                external_id=norm_id.external_id,
                display_name=norm_id.display_name,
                identity_type=norm_id.identity_type,
                vanity_name=norm_id.vanity_name,
                profile_url=norm_id.profile_url,
                username=norm_id.native_profile_id,
                project_id=project_id,
            )
            identity_map[(norm_id.external_namespace, norm_id.external_id)] = persisted_id.id
            identity_by_ext_id[norm_id.external_id] = persisted_id.id

        for norm_conn in bundle.connections:
            acct_id = norm_conn.account_identity_external_id or norm_conn.external_id
            acct_internal_id = identity_by_ext_id.get(acct_id)
            if acct_internal_id is None:
                acct_internal_id = self.repository.upsert_identity(
                    platform_id=capture.platform_id,
                    external_namespace="linkedin:id",
                    external_id=acct_id,
                    display_name=None,
                    project_id=project_id,
                ).id
                identity_by_ext_id[acct_id] = acct_internal_id
            self.repository.upsert_connection(
                platform_id=capture.platform_id,
                external_namespace=norm_conn.external_namespace,
                external_id=norm_conn.external_id,
                account_identity_id=acct_internal_id,
                project_id=project_id,
            )

        conv_id_by_ext_key: dict[str, str] = {}
        for norm_conv in bundle.conversations:
            conv, conv_change = self.repository.upsert_conversation(
                platform_id=capture.platform_id,
                external_namespace=norm_conv.external_namespace,
                external_id=norm_conv.external_id,
                subject=norm_conv.subject,
                conversation_type=norm_conv.conversation_type,
                source_url=norm_conv.source_url,
                capture_id=capture.capture_id,
                project_id=project_id,
            )
            if conv_change is not None:
                changes.append(conv_change)

            candidate_keys = [
                k
                for k in (
                    norm_conv.external_id,
                    norm_conv.activity_id,
                    norm_conv.thread_urn,
                    norm_conv.root_urn,
                )
                if k
            ]
            for ck in candidate_keys:
                conv_id_by_ext_key[ck] = conv.id
            link_fn = getattr(self.repository, "link_notifications_to_conversation", None)
            if callable(link_fn) and candidate_keys:
                link_fn(
                    conversation_id=conv.id,
                    external_keys=candidate_keys,
                    project_id=project_id,
                )

            for participant_ext_id in norm_conv.participant_external_ids:
                p_id = identity_by_ext_id.get(participant_ext_id)
                if p_id is not None:
                    self.repository.upsert_participant(conv.id, p_id)

            msg_id_by_ext_id: dict[str, str] = {}
            for norm_msg in norm_conv.messages:
                author_id = None
                if norm_msg.author_external_id:
                    author_id = identity_map.get(
                        (norm_msg.author_namespace, norm_msg.author_external_id)
                    ) or identity_by_ext_id.get(norm_msg.author_external_id)
                    if author_id is None:
                        author_id = self.repository.upsert_identity(
                            platform_id=capture.platform_id,
                            external_namespace=norm_msg.author_namespace,
                            external_id=norm_msg.author_external_id,
                            display_name=norm_msg.author_display_name,
                            project_id=project_id,
                        ).id
                        identity_by_ext_id[norm_msg.author_external_id] = author_id

                if author_id is not None:
                    self.repository.upsert_participant(conv.id, author_id)

                parent_msg_id = (
                    msg_id_by_ext_id.get(norm_msg.parent_external_id)
                    if norm_msg.parent_external_id
                    else None
                )
                msg, msg_change = self.repository.upsert_message(
                    platform_id=capture.platform_id,
                    external_namespace=norm_msg.external_namespace,
                    external_id=norm_msg.external_id,
                    conversation_id=conv.id,
                    author_identity_id=author_id,
                    message_type=norm_msg.message_type,
                    content=norm_msg.content,
                    capture_id=capture.capture_id,
                    created_at=_parse_optional_dt(norm_msg.created_at),
                    relative_timestamp=norm_msg.relative_timestamp,
                    parent_message_id=parent_msg_id,
                    project_id=project_id,
                )
                msg_id_by_ext_id[norm_msg.external_id] = msg.id
                if msg_change is not None:
                    changes.append(msg_change)

                for norm_mention in norm_msg.mentions:
                    mentioned_id = None
                    if norm_mention.target_identity_external_id:
                        ns = norm_mention.target_identity_namespace or "linkedin:id"
                        mentioned_id = identity_map.get(
                            (ns, norm_mention.target_identity_external_id)
                        ) or identity_by_ext_id.get(norm_mention.target_identity_external_id)
                    _, mention_change = self.repository.upsert_mention(
                        platform_id=capture.platform_id,
                        external_namespace=norm_mention.external_namespace,
                        external_id=norm_mention.external_id,
                        message_id=msg.id,
                        mentioned_identity_id=mentioned_id,
                        mention_text=norm_mention.mention_text,
                        is_explicit_link=norm_mention.is_explicit_link,
                        capture_id=capture.capture_id,
                        project_id=project_id,
                    )
                    if mention_change is not None:
                        changes.append(mention_change)

        find_conv_fn = getattr(self.repository, "find_conversation_id_by_external_key", None)
        for norm_notif in bundle.notifications:
            recipient_id = identity_map.get(
                (norm_notif.recipient_namespace, norm_notif.recipient_external_id)
            ) or identity_by_ext_id.get(norm_notif.recipient_external_id)
            if recipient_id is None:
                recipient_id = self.repository.upsert_identity(
                    platform_id=capture.platform_id,
                    external_namespace=norm_notif.recipient_namespace,
                    external_id=norm_notif.recipient_external_id,
                    display_name=None,
                    project_id=project_id,
                ).id
                identity_by_ext_id[norm_notif.recipient_external_id] = recipient_id

            actor_id = None
            if norm_notif.actor_external_id:
                actor_ns = norm_notif.actor_namespace or "linkedin:vanity"
                actor_id = identity_map.get(
                    (actor_ns, norm_notif.actor_external_id)
                ) or identity_by_ext_id.get(norm_notif.actor_external_id)
                if actor_id is None:
                    actor_id = self.repository.upsert_identity(
                        platform_id=capture.platform_id,
                        external_namespace=actor_ns,
                        external_id=norm_notif.actor_external_id,
                        display_name=norm_notif.actor_display_name,
                        project_id=project_id,
                    ).id
                    identity_by_ext_id[norm_notif.actor_external_id] = actor_id

            related_obj_id = norm_notif.related_object_external_id
            if (
                norm_notif.related_object_type == "Conversation"
                and related_obj_id
            ):
                resolved_conv_id = conv_id_by_ext_key.get(related_obj_id)
                if resolved_conv_id is None and callable(find_conv_fn):
                    resolved_conv_id = find_conv_fn(
                        platform_id=capture.platform_id,
                        external_id=related_obj_id,
                        project_id=project_id,
                    )
                if resolved_conv_id is not None:
                    related_obj_id = resolved_conv_id

            _, notif_change = self.repository.upsert_notification(
                platform_id=capture.platform_id,
                external_namespace=norm_notif.external_namespace,
                external_id=norm_notif.external_id,
                recipient_identity_id=recipient_id,
                actor_identity_id=actor_id,
                notification_type=norm_notif.notification_type,
                related_object_type=norm_notif.related_object_type,
                related_object_id=related_obj_id,
                summary=norm_notif.summary,
                source_url=norm_notif.source_url,
                target_url=norm_notif.target_url,
                relative_timestamp=norm_notif.relative_timestamp,
                read_at=_parse_optional_dt(norm_notif.read_at),
                created_at=_parse_optional_dt(norm_notif.created_at),
                capture_id=capture.capture_id,
                project_id=project_id,
            )
            if notif_change is not None:
                changes.append(notif_change)

        record_changes = getattr(self.repository, "record_changes", None)
        if callable(record_changes) and changes:
            record_changes(changes)

        return IngestionResult(capture_id=capture.capture_id, changes=tuple(changes))
