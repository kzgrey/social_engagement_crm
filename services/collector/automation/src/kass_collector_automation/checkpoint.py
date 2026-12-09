from __future__ import annotations

from typing import Callable, Protocol

from kass_canonical import SyncCheckpoint
from kass_contracts import RawCapture


class CheckpointStore(Protocol):
    def get(
        self, platform_connection_id: str, resource_type: str, scope_key: str
    ) -> SyncCheckpoint | None: ...

    def save(self, checkpoint: SyncCheckpoint) -> None: ...


class InMemoryCheckpointStore:
    """In-memory SyncCheckpoint store for local tests and POC runs."""

    def __init__(self) -> None:
        self._records: dict[tuple[str, str, str], SyncCheckpoint] = {}

    def get(
        self, platform_connection_id: str, resource_type: str, scope_key: str
    ) -> SyncCheckpoint | None:
        return self._records.get((platform_connection_id, resource_type, scope_key))

    def save(self, checkpoint: SyncCheckpoint) -> None:
        key = (
            checkpoint.platform_connection_id,
            checkpoint.resource_type,
            checkpoint.scope_key,
        )
        self._records[key] = checkpoint


def emit_with_checkpoint(
    capture: RawCapture,
    next_checkpoint: SyncCheckpoint,
    submit_capture: Callable[[RawCapture], bool],
    store: CheckpointStore,
) -> bool:
    """Advance SyncCheckpoint only after the capture is durably accepted (Section 6.2)."""
    accepted = submit_capture(capture)
    if accepted:
        store.save(next_checkpoint)
    return accepted
