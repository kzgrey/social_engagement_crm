from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Callable, Protocol

from kass_canonical import SyncCheckpoint
from kass_contracts import RawCapture


def ensure_utf8_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 (errors='replace') so emojis never crash on Windows cp1252."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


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


class JsonFileCheckpointStore:
    """JSON-persisted SyncCheckpoint store for resumable collection runs."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._records: dict[str, dict[str, object]] = {}
        self._load()

    @staticmethod
    def _key_str(platform_connection_id: str, resource_type: str, scope_key: str) -> str:
        return f"{platform_connection_id}|{resource_type}|{scope_key}"

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._records = raw
        except (OSError, json.JSONDecodeError):
            self._records = {}

    def get(
        self, platform_connection_id: str, resource_type: str, scope_key: str
    ) -> SyncCheckpoint | None:
        entry = self._records.get(
            self._key_str(platform_connection_id, resource_type, scope_key)
        )
        if not isinstance(entry, dict):
            return None
        ts_raw = entry.get("last_successful_sync_at")
        parsed_ts = datetime.now(timezone.utc)
        if isinstance(ts_raw, str):
            try:
                parsed_ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            except ValueError:
                pass
        return SyncCheckpoint(
            platform_connection_id=platform_connection_id,
            resource_type=resource_type,
            scope_key=scope_key,
            checkpoint_data=dict(entry.get("checkpoint_data") or {}),  # type: ignore[arg-type]
            checkpoint_version=int(entry.get("checkpoint_version") or 1),  # type: ignore[arg-type]
            last_successful_sync_at=parsed_ts,
        )

    def save(self, checkpoint: SyncCheckpoint) -> None:
        key = self._key_str(
            checkpoint.platform_connection_id,
            checkpoint.resource_type,
            checkpoint.scope_key,
        )
        self._records[key] = {
            "platform_connection_id": checkpoint.platform_connection_id,
            "resource_type": checkpoint.resource_type,
            "scope_key": checkpoint.scope_key,
            "checkpoint_data": checkpoint.checkpoint_data,
            "checkpoint_version": checkpoint.checkpoint_version,
            "last_successful_sync_at": checkpoint.last_successful_sync_at.isoformat(),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(self._records, indent=2), encoding="utf-8")
        tmp_path.replace(self.path)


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
