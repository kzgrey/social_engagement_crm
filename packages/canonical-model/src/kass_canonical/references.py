from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class ExternalReference:
    """Maps a source-native identifier to a canonical internal entity, isolated per project."""

    entity_type: str
    entity_id: str
    platform_id: str
    external_type: str
    external_namespace: str
    external_id: str
    project_id: str = "Default"
    last_synced_at: datetime = field(default_factory=_utc_now)
    deleted_at: Optional[datetime] = None

    def __post_init__(self) -> None:
        for attr in (
            "project_id",
            "entity_type",
            "entity_id",
            "platform_id",
            "external_type",
            "external_namespace",
            "external_id",
        ):
            val = getattr(self, attr)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"ExternalReference.{attr} must be a non-empty string")

    def uniqueness_key(self) -> tuple[str, str, str, str, str]:
        """Project-segregated uniqueness tuple."""
        return (
            self.project_id,
            self.platform_id,
            self.external_type,
            self.external_namespace,
            self.external_id,
        )


@dataclass
class SyncCheckpoint:
    """Platform-specific collection progress marker owned by the Collector."""

    platform_connection_id: str
    resource_type: str
    scope_key: str
    checkpoint_data: dict[str, Any]
    checkpoint_version: int = 1
    last_successful_sync_at: datetime = field(default_factory=_utc_now)


@dataclass
class PublishingReference:
    """Destination record mapping owned by the Publisher."""

    destination_connection_id: str
    entity_type: str
    entity_id: str
    destination_object_type: str
    destination_scope: str
    destination_external_id: str
    last_published_revision: int
    last_published_at: datetime = field(default_factory=_utc_now)
    payload_sha256: Optional[str] = None
