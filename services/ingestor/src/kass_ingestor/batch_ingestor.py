from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Protocol

from kass_contracts import RawCapture
from kass_ingestor.cli import _load_capture_metadata, _load_sidecar_frames
from kass_ingestor.service import IngestorService


_FRAME_SIDECAR_RE = re.compile(r"_frame-[^/\\]+\.html$", re.IGNORECASE)


class CaptureIngestionStore(Protocol):
    def transaction(self) -> Any: ...

    def should_skip_capture(
        self, relative_path: str, content_sha256: str, *, force: bool = False
    ) -> bool: ...

    def record_capture_file(
        self,
        *,
        relative_path: str,
        project_name: str | None,
        source_name: str | None,
        content_sha256: str,
        capture_id: str,
        status: str,
        entity_counts: dict[str, int] | None = None,
        warnings: list[str] | None = None,
        error_message: str | None = None,
        normalizer_version: str = "1.0",
    ) -> None: ...


@dataclass(frozen=True)
class ScanSummary:
    root_dir: str
    scanned: int
    ingested: int
    skipped: int
    quarantined: int
    failed: int
    changes_emitted: int
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_capture_sha256(html_path: Path) -> str:
    """Compute a deterministic SHA-256 hash across the capture HTML and its sibling sidecars."""
    hasher = hashlib.sha256()
    hasher.update(b"MAIN:")
    hasher.update(html_path.read_bytes())

    meta_path = html_path.with_suffix(".capture.json")
    if meta_path.is_file():
        hasher.update(b"META:")
        hasher.update(meta_path.read_bytes())

    frames_path = html_path.with_suffix(".frames.json")
    if frames_path.is_file():
        hasher.update(b"FRAMES:")
        hasher.update(frames_path.read_bytes())
        try:
            manifest = json.loads(frames_path.read_text(encoding="utf-8"))
            for entry in manifest.get("frames") or []:
                if isinstance(entry, dict) and entry.get("filename"):
                    frame_file = frames_path.parent / str(entry["filename"])
                    if frame_file.is_file():
                        hasher.update(str(entry["filename"]).encode("utf-8"))
                        hasher.update(frame_file.read_bytes())
        except (OSError, json.JSONDecodeError):
            pass

    return hasher.hexdigest()


def _infer_capture_context(
    html_path: Path, root_dir: Path, capture_meta: dict[str, Any] | None
) -> tuple[str | None, str | None, str]:
    rel_parts = html_path.relative_to(root_dir).parts
    project_name: str | None = None
    source_name: str | None = None

    if len(rel_parts) >= 3 and rel_parts[1] == "RawData":
        project_name = rel_parts[0]
        source_name = rel_parts[2]

    if capture_meta:
        if isinstance(capture_meta.get("project"), str) and capture_meta["project"].strip():
            project_name = capture_meta["project"].strip()
        if isinstance(capture_meta.get("source"), str) and capture_meta["source"].strip():
            source_name = capture_meta["source"].strip()

    platform_id = "linkedin"
    if source_name:
        lower_src = source_name.lower()
        if "linkedin" in lower_src:
            platform_id = "linkedin"
        else:
            platform_id = lower_src

    return project_name, source_name, platform_id


class CaptureDirectoryIngestor:
    """Scans a capture repository directory and idempotently ingests new/changed captures."""

    def __init__(
        self,
        *,
        repository: Any,
        root_dir: Path,
        min_file_age_s: float = 1.0,
    ) -> None:
        self.repository = repository
        self.root_dir = Path(root_dir)
        self.min_file_age_s = min_file_age_s
        self.service = IngestorService(repository)

    def discover_capture_files(self) -> list[Path]:
        if not self.root_dir.exists():
            return []
        files = [
            p
            for p in sorted(self.root_dir.rglob("*.html"))
            if p.is_file() and not _FRAME_SIDECAR_RE.search(p.name)
        ]
        return files

    def scan(self, *, reprocess: bool = False) -> ScanSummary:
        if reprocess:
            reconcile_fn = getattr(
                self.repository, "reconcile_linkedin_conversation_threads", None
            )
            if callable(reconcile_fn):
                with self.repository.transaction():
                    reconcile_fn()

        files = self.discover_capture_files()
        now = time.time()
        scanned = 0
        ingested = 0
        skipped = 0
        quarantined = 0
        failed = 0
        changes_emitted = 0
        errors: list[str] = []

        for html_path in files:
            try:
                if self.min_file_age_s > 0:
                    mtime = html_path.stat().st_mtime
                    if (now - mtime) < self.min_file_age_s:
                        continue

                scanned += 1
                rel_path = html_path.relative_to(self.root_dir).as_posix()
                digest = compute_capture_sha256(html_path)
                capture_id = f"file:{digest[:16]}"

                if self.repository.should_skip_capture(rel_path, digest, force=reprocess):
                    skipped += 1
                    continue

                capture_meta = _load_capture_metadata(html_path)
                project_name, source_name, platform_id = _infer_capture_context(
                    html_path, self.root_dir, capture_meta
                )
                frames = _load_sidecar_frames(html_path, None)
                html_text = html_path.read_text(encoding="utf-8", errors="replace")

                payload: dict[str, Any] = {
                    "html": html_text,
                    "frames": frames,
                }
                if capture_meta:
                    if isinstance(capture_meta.get("conversation"), dict):
                        payload["conversation"] = capture_meta["conversation"]
                    if isinstance(capture_meta.get("notifications"), list):
                        payload["notifications"] = capture_meta["notifications"]
                    if isinstance(capture_meta.get("viewer"), dict):
                        payload["viewer"] = capture_meta["viewer"]
                    if isinstance(capture_meta.get("url"), str) and capture_meta["url"].strip():
                        payload["url"] = capture_meta["url"].strip()
                    if isinstance(capture_meta.get("captureScope"), str) and capture_meta["captureScope"].strip():
                        payload["captureScope"] = capture_meta["captureScope"].strip()

                captured_at_dt: datetime | None = None
                if capture_meta and isinstance(capture_meta.get("capturedAt"), str):
                    try:
                        raw_ts = capture_meta["capturedAt"].strip().replace("Z", "+00:00")
                        parsed_ts = datetime.fromisoformat(raw_ts)
                        captured_at_dt = (
                            parsed_ts
                            if parsed_ts.tzinfo is not None
                            else parsed_ts.replace(tzinfo=timezone.utc)
                        )
                    except ValueError:
                        captured_at_dt = None

                resource_type = (
                    str(capture_meta["resourceType"])
                    if capture_meta and capture_meta.get("resourceType")
                    else "html_document"
                )
                project_id = project_name or "Default"
                capture = RawCapture(
                    capture_id=capture_id,
                    project_id=project_id,
                    platform_id=platform_id,
                    platform_connection_id=project_id,
                    resource_type=resource_type,
                    payload_format="captured-html",
                    payload_version="1.0",
                    payload=payload,
                    **(
                        {"captured_at": captured_at_dt}
                        if captured_at_dt is not None
                        else {}
                    ),
                )

                with self.repository.transaction():
                    result = self.service.ingest(capture)
                    if result.quarantined:
                        quarantined += 1
                        self.repository.record_capture_file(
                            relative_path=rel_path,
                            project_name=project_name,
                            source_name=source_name,
                            content_sha256=digest,
                            capture_id=capture_id,
                            status="quarantined",
                            entity_counts={},
                            warnings=[],
                            error_message=result.quarantine_reason,
                        )
                    else:
                        ingested += 1
                        changes_emitted += len(result.changes)
                        counts: dict[str, int] = {"changes": len(result.changes)}
                        for ch in result.changes:
                            key = f"{ch.entity_type}:{ch.operation.value}"
                            counts[key] = counts.get(key, 0) + 1
                        self.repository.record_capture_file(
                            relative_path=rel_path,
                            project_name=project_name,
                            source_name=source_name,
                            content_sha256=digest,
                            capture_id=capture_id,
                            status="ingested",
                            entity_counts=counts,
                            warnings=[],
                            error_message=None,
                        )
            except Exception as exc:
                failed += 1
                err_msg = f"{html_path}: {exc}"
                errors.append(err_msg)
                try:
                    rel_path = html_path.relative_to(self.root_dir).as_posix()
                    self.repository.record_capture_file(
                        relative_path=rel_path,
                        project_name=None,
                        source_name=None,
                        content_sha256="",
                        capture_id="error",
                        status="failed",
                        entity_counts={},
                        warnings=[],
                        error_message=str(exc),
                    )
                except Exception:
                    pass

        return ScanSummary(
            root_dir=str(self.root_dir),
            scanned=scanned,
            ingested=ingested,
            skipped=skipped,
            quarantined=quarantined,
            failed=failed,
            changes_emitted=changes_emitted,
            errors=tuple(errors[:20]),
        )


def main(argv: list[str] | None = None) -> int:
    from kass_ingestor.postgres_repository import PostgresCanonicalRepository

    parser = argparse.ArgumentParser(
        description="Ingest captured HTML/.capture.json files from disk into PostgreSQL."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(os.environ.get("RAW_CAPTURE_DIR", "/data")),
        help="Capture repository directory to scan (default: $RAW_CAPTURE_DIR or /data)",
    )
    parser.add_argument(
        "--database-url",
        default=os.environ.get(
            "DATABASE_URL", "postgresql+psycopg://kass:kass@127.0.0.1:5432/kass_crm"
        ).replace("postgresql+psycopg://", "postgresql://"),
        help="PostgreSQL connection URI",
    )
    parser.add_argument(
        "--reprocess",
        action="store_true",
        help="Re-parse and upsert files even if already recorded with matching SHA-256",
    )
    args = parser.parse_args(argv)

    repo = PostgresCanonicalRepository(args.database_url)
    repo.ensure_schema()
    summary = CaptureDirectoryIngestor(
        repository=repo, root_dir=args.root, min_file_age_s=0.0
    ).scan(reprocess=args.reprocess)
    print(json.dumps(summary.to_dict(), indent=2))
    return 1 if summary.failed > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
