from __future__ import annotations

from dataclasses import dataclass

from kass_contracts import CanonicalChange, RawCapture
from kass_ingestor.normalizers import LinkedInNormalizer, PlatformNormalizer
from kass_ingestor.repository import InMemoryCanonicalRepository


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
        repository: InMemoryCanonicalRepository,
        normalizers: dict[str, PlatformNormalizer] | None = None,
    ) -> None:
        self.repository = repository
        self.normalizers: dict[str, PlatformNormalizer] = normalizers or {
            "linkedin": LinkedInNormalizer(),
        }

    def ingest(self, capture: RawCapture) -> IngestionResult:
        normalizer = self.normalizers.get(capture.platform_id)
        if normalizer is None:
            reason = f"No normalizer registered for platform '{capture.platform_id}'"
            self.repository.quarantine(capture.capture_id, reason)
            return IngestionResult(
                capture_id=capture.capture_id,
                changes=(),
                quarantined=True,
                quarantine_reason=reason,
            )

        try:
            normalized_conversations = normalizer.normalize(capture)
        except ValueError as exc:
            reason = str(exc)
            self.repository.quarantine(capture.capture_id, reason)
            return IngestionResult(
                capture_id=capture.capture_id,
                changes=(),
                quarantined=True,
                quarantine_reason=reason,
            )

        changes: list[CanonicalChange] = []
        for norm_conv in normalized_conversations:
            conv, conv_change = self.repository.upsert_conversation(
                platform_id=capture.platform_id,
                external_namespace=norm_conv.external_namespace,
                external_id=norm_conv.external_id,
                subject=norm_conv.subject,
                capture_id=capture.capture_id,
            )
            if conv_change is not None:
                changes.append(conv_change)

            for norm_msg in norm_conv.messages:
                author_id = None
                if norm_msg.author_external_id:
                    identity = self.repository.upsert_identity(
                        platform_id=capture.platform_id,
                        external_namespace="linkedin:global",
                        external_id=norm_msg.author_external_id,
                        display_name=norm_msg.author_display_name,
                    )
                    author_id = identity.id

                _, msg_change = self.repository.upsert_message(
                    platform_id=capture.platform_id,
                    external_namespace=norm_msg.external_namespace,
                    external_id=norm_msg.external_id,
                    conversation_id=conv.id,
                    author_identity_id=author_id,
                    message_type=norm_msg.message_type,
                    content=norm_msg.content,
                    capture_id=capture.capture_id,
                )
                if msg_change is not None:
                    changes.append(msg_change)

        return IngestionResult(capture_id=capture.capture_id, changes=tuple(changes))
