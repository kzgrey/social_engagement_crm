from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
import json
from typing import Any, Optional
import uuid


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _new_id() -> str:
    return str(uuid.uuid4())


def _parse_datetime(value: datetime | str) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _serialize_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {k: _serialize_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_serialize_value(v) for v in value]
    return value


class ChangeOperation(str, Enum):
    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"


class AssignmentSource(str, Enum):
    AI = "ai"
    RULE = "rule"
    HUMAN = "human"


class PublishingStatus(str, Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class RawCapture:
    """Collector output envelope representing platform-native source data."""

    platform_id: str
    platform_connection_id: str
    resource_type: str
    payload_format: str
    payload_version: str
    payload: dict[str, Any]
    project_id: str = "Default"
    capture_id: str = field(default_factory=_new_id)
    captured_at: datetime = field(default_factory=_utc_now)

    def __post_init__(self) -> None:
        for field_name in (
            "capture_id",
            "project_id",
            "platform_id",
            "platform_connection_id",
            "resource_type",
            "payload_format",
            "payload_version",
        ):
            val = getattr(self, field_name)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"RawCapture.{field_name} must be a non-empty string")
        if not isinstance(self.payload, dict):
            raise ValueError("RawCapture.payload must be a dictionary")
        object.__setattr__(self, "captured_at", _parse_datetime(self.captured_at))

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))

    def to_json(self) -> str:
        return json.dumps(self.to_dict())

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RawCapture:
        return cls(
            capture_id=data.get("capture_id") or data.get("captureId") or _new_id(),
            project_id=(
                data.get("project_id")
                or data.get("projectId")
                or data.get("project")
                or "Default"
            ),
            platform_id=data.get("platform_id") or data["platformId"],
            platform_connection_id=(
                data.get("platform_connection_id") or data["platformConnectionId"]
            ),
            resource_type=data.get("resource_type") or data["resourceType"],
            captured_at=data.get("captured_at") or data.get("capturedAt") or _utc_now(),
            payload_format=data.get("payload_format") or data["payloadFormat"],
            payload_version=data.get("payload_version") or data["payloadVersion"],
            payload=data["payload"],
        )


@dataclass(frozen=True)
class CanonicalChange:
    """Ingestor output describing a committed mutation to canonical data."""

    entity_type: str
    entity_id: str
    operation: ChangeOperation
    revision: int
    capture_id: str
    project_id: str = "Default"
    change_id: str = field(default_factory=_new_id)
    occurred_at: datetime = field(default_factory=_utc_now)

    def __post_init__(self) -> None:
        if not isinstance(self.operation, ChangeOperation):
            object.__setattr__(self, "operation", ChangeOperation(self.operation))
        if self.revision < 1:
            raise ValueError("CanonicalChange.revision must be >= 1")
        object.__setattr__(self, "occurred_at", _parse_datetime(self.occurred_at))

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass(frozen=True)
class EnrichmentChange:
    """Enricher output describing a committed change to derived data."""

    entity_type: str
    entity_id: str
    enrichment_type: str
    revision: int
    input_revision: int
    assignment_source: AssignmentSource
    project_id: str = "Default"
    change_id: str = field(default_factory=_new_id)
    occurred_at: datetime = field(default_factory=_utc_now)
    confidence: Optional[float] = None
    model_or_rule_version: Optional[str] = None
    evidence: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.assignment_source, AssignmentSource):
            object.__setattr__(
                self, "assignment_source", AssignmentSource(self.assignment_source)
            )
        if self.confidence is not None and not (0.0 <= self.confidence <= 1.0):
            raise ValueError("EnrichmentChange.confidence must be between 0.0 and 1.0")
        object.__setattr__(self, "occurred_at", _parse_datetime(self.occurred_at))

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))


@dataclass(frozen=True)
class PublishingResult:
    """Publisher output recording a destination publishing attempt."""

    destination_connection_id: str
    entity_type: str
    entity_id: str
    published_revision: int
    operation: ChangeOperation
    status: PublishingStatus
    publishing_attempt_id: str = field(default_factory=_new_id)
    destination_external_id: Optional[str] = None
    attempted_at: datetime = field(default_factory=_utc_now)
    failure_reason: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.operation, ChangeOperation):
            object.__setattr__(self, "operation", ChangeOperation(self.operation))
        if not isinstance(self.status, PublishingStatus):
            object.__setattr__(self, "status", PublishingStatus(self.status))
        object.__setattr__(self, "attempted_at", _parse_datetime(self.attempted_at))

    def to_dict(self) -> dict[str, Any]:
        return _serialize_value(asdict(self))
