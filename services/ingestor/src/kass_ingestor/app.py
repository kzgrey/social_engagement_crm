from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import threading
import time
from typing import Any

from fastapi import FastAPI, HTTPException, Query

from kass_ingestor.batch_ingestor import CaptureDirectoryIngestor, ScanSummary
from kass_ingestor.postgres_repository import PostgresCanonicalRepository


def normalize_psycopg_url(database_url: str) -> str:
    return database_url.replace("postgresql+psycopg://", "postgresql://", 1)


def wait_for_database(repo: PostgresCanonicalRepository, *, max_attempts: int = 30) -> None:
    last_err: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            if repo.ping():
                return
        except Exception as exc:
            last_err = exc
        if attempt < max_attempts:
            time.sleep(1.0)
    raise RuntimeError(f"PostgreSQL was not ready after {max_attempts}s: {last_err}")


def create_app(
    *,
    database_url: str | None = None,
    raw_capture_dir: Path | None = None,
    poll_interval_s: float | None = None,
    enable_background_poller: bool = True,
) -> FastAPI:
    db_url = normalize_psycopg_url(
        database_url
        or os.environ.get(
            "DATABASE_URL", "postgresql://kass:kass@postgres:5432/kass_crm"
        )
    )
    capture_dir = Path(raw_capture_dir or os.environ.get("RAW_CAPTURE_DIR", "/data"))
    interval_s = (
        poll_interval_s
        if poll_interval_s is not None
        else float(os.environ.get("INGEST_POLL_INTERVAL_SECONDS", "5.0"))
    )

    repo = PostgresCanonicalRepository(db_url)
    scanner = CaptureDirectoryIngestor(repository=repo, root_dir=capture_dir)
    scan_lock = threading.Lock()
    state: dict[str, Any] = {
        "lastScanAt": None,
        "lastScanSummary": None,
        "lastError": None,
    }
    stop_event = threading.Event()

    def run_scan_once(*, reprocess: bool = False) -> ScanSummary:
        with scan_lock:
            try:
                summary = scanner.scan(reprocess=reprocess)
                state["lastScanAt"] = datetime.now(timezone.utc).isoformat()
                state["lastScanSummary"] = summary.to_dict()
                state["lastError"] = (
                    summary.errors[0] if summary.errors else None
                )
                return summary
            except Exception as exc:
                state["lastScanAt"] = datetime.now(timezone.utc).isoformat()
                state["lastError"] = str(exc)
                raise

    def _poller_loop() -> None:
        while not stop_event.is_set():
            try:
                run_scan_once(reprocess=False)
            except Exception:
                pass
            stop_event.wait(max(1.0, interval_s))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        wait_for_database(repo)
        repo.ensure_schema()
        poller_thread: threading.Thread | None = None
        if enable_background_poller and interval_s > 0:
            poller_thread = threading.Thread(
                target=_poller_loop, name="kass-ingestor-poller", daemon=True
            )
            poller_thread.start()
        try:
            yield
        finally:
            stop_event.set()
            if poller_thread is not None:
                poller_thread.join(timeout=2.0)

    app = FastAPI(title="kass-ingestor", version="0.1.0", lifespan=lifespan)

    @app.get("/health")
    def health() -> dict[str, Any]:
        try:
            db_ok = repo.ping()
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Database unreachable: {exc}") from exc
        return {
            "ok": db_ok,
            "service": "kass-ingestor",
            "rawCaptureDir": str(capture_dir),
            "pollIntervalSeconds": interval_s,
            "lastScanAt": state["lastScanAt"],
            "lastScanSummary": state["lastScanSummary"],
            "lastError": state["lastError"],
        }

    @app.get("/stats")
    def stats() -> dict[str, Any]:
        return {
            "ok": True,
            "rawCaptureDir": str(capture_dir),
            "lastScanAt": state["lastScanAt"],
            "lastScanSummary": state["lastScanSummary"],
            **repo.get_stats(),
        }

    @app.post("/ingest/scan")
    def trigger_scan(reprocess: bool = Query(default=False)) -> dict[str, Any]:
        summary = run_scan_once(reprocess=reprocess)
        return {"ok": summary.failed == 0, **summary.to_dict()}

    return app
