from __future__ import annotations

from typing import Any

from kass_ingestor.postgres_repository import PostgresCanonicalRepository
from kass_ingestor.repository import CanonicalRepository, InMemoryCanonicalRepository
from kass_ingestor.service import IngestionResult, IngestorService

__all__ = [
    "CanonicalRepository",
    "CaptureDirectoryIngestor",
    "InMemoryCanonicalRepository",
    "IngestionResult",
    "IngestorService",
    "PostgresCanonicalRepository",
    "ScanSummary",
    "compute_capture_sha256",
]


def __getattr__(name: str) -> Any:
    if name in {"CaptureDirectoryIngestor", "ScanSummary", "compute_capture_sha256"}:
        from kass_ingestor import batch_ingestor

        return getattr(batch_ingestor, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
