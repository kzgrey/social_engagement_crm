from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import logging
import os
import threading
import time
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query

from kass_enricher.models import EnrichmentScanSummary
from kass_enricher.openai_client import OpenAIConfig, OpenAIConversationAnalyzer
from kass_enricher.postgres_repository import PostgresEnrichmentRepository
from kass_enricher.service import EnricherService


logger = logging.getLogger(__name__)


def normalize_psycopg_url(database_url: str) -> str:
    return database_url.replace("postgresql+psycopg://", "postgresql://", 1)


def wait_for_database(
    repo: PostgresEnrichmentRepository, *, max_attempts: int = 30
) -> None:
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
    poll_interval_s: float | None = None,
    batch_size: int | None = None,
    enable_background_poller: bool = True,
    openai_config: Optional[OpenAIConfig] = None,
) -> FastAPI:
    db_url = normalize_psycopg_url(
        database_url
        or os.environ.get(
            "DATABASE_URL", "postgresql://kass:kass@postgres:5432/kass_crm"
        )
    )
    interval_s = (
        poll_interval_s
        if poll_interval_s is not None
        else float(os.environ.get("ENRICH_POLL_INTERVAL_SECONDS", "10.0"))
    )
    conv_batch = (
        batch_size
        if batch_size is not None
        else int(os.environ.get("ENRICH_BATCH_SIZE", "25"))
    )
    ai_cfg = openai_config or OpenAIConfig.from_env()
    analyzer = OpenAIConversationAnalyzer(ai_cfg) if ai_cfg.enabled else None

    repo = PostgresEnrichmentRepository(db_url)
    service = EnricherService(repository=repo, openai_analyzer=analyzer)
    scan_lock = threading.Lock()
    state: dict[str, Any] = {
        "lastScanAt": None,
        "lastScanSummary": None,
        "lastError": None,
    }
    stop_event = threading.Event()

    def run_scan_once(
        *,
        project_id: Optional[str] = None,
        force: bool = False,
        limit: Optional[int] = None,
    ) -> EnrichmentScanSummary:
        with scan_lock:
            try:
                summary = service.run_backfill_scan(
                    project_id=project_id,
                    force=force,
                    conversation_limit=limit or conv_batch,
                )
                state["lastScanAt"] = datetime.now(timezone.utc).isoformat()
                state["lastScanSummary"] = summary.to_dict()
                state["lastError"] = summary.errors[0] if summary.errors else None
                return summary
            except Exception as exc:
                state["lastScanAt"] = datetime.now(timezone.utc).isoformat()
                state["lastError"] = str(exc)
                raise

    def _poller_loop() -> None:
        while not stop_event.is_set():
            has_more = False
            try:
                summary = run_scan_once()
                has_more = (
                    summary.conversations_enriched > 0
                    or summary.notifications_enriched > 0
                    or summary.identities_resolved > 0
                ) and (
                    summary.conversations_found >= conv_batch
                    or summary.notifications_found >= conv_batch
                    or summary.identities_found >= 200
                )
            except Exception:
                logger.exception("Enricher background poll iteration failed")
                has_more = False
            # Drain large historical backlogs quickly before idling at poll interval
            if not has_more:
                stop_event.wait(max(1.0, interval_s))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        wait_for_database(repo)
        repo.ensure_schema()
        poller_thread: threading.Thread | None = None
        if enable_background_poller and interval_s > 0:
            poller_thread = threading.Thread(
                target=_poller_loop, name="kass-enricher-poller", daemon=True
            )
            poller_thread.start()
        try:
            yield
        finally:
            stop_event.set()
            if poller_thread is not None:
                poller_thread.join(timeout=2.0)
            if analyzer is not None:
                analyzer.close()

    app = FastAPI(title="kass-enricher", version="0.1.0", lifespan=lifespan)

    @app.get("/health")
    def health() -> dict[str, Any]:
        try:
            db_ok = repo.ping()
        except Exception as exc:
            raise HTTPException(
                status_code=503, detail=f"Database unreachable: {exc}"
            ) from exc
        return {
            "ok": db_ok,
            "service": "kass-enricher",
            "openaiConfigured": ai_cfg.enabled,
            "modelVersion": service.active_model_version,
            "pollIntervalSeconds": interval_s,
            "batchSize": conv_batch,
            "lastScanAt": state["lastScanAt"],
            "lastScanSummary": state["lastScanSummary"],
            "lastError": state["lastError"],
        }

    @app.get("/stats")
    def stats() -> dict[str, Any]:
        return {
            "ok": True,
            "openaiConfigured": ai_cfg.enabled,
            "modelVersion": service.active_model_version,
            "lastScanAt": state["lastScanAt"],
            "lastScanSummary": state["lastScanSummary"],
            **repo.get_stats(),
        }

    @app.post("/enrich/scan")
    def trigger_scan(
        project_id: Optional[str] = Query(default=None),
        force: bool = Query(default=False),
        limit: int = Query(default=conv_batch, ge=1, le=500),
    ) -> dict[str, Any]:
        summary = run_scan_once(project_id=project_id, force=force, limit=limit)
        ok = (
            summary.conversations_failed == 0
            and summary.notifications_failed == 0
            and summary.identities_failed == 0
        )
        return {"ok": ok, **summary.to_dict()}

    @app.post("/enrich/conversations/{conversation_id}")
    def enrich_single_conversation(conversation_id: str) -> dict[str, Any]:
        ctx = repo.get_conversation_context(conversation_id)
        if ctx is None:
            raise HTTPException(
                status_code=404, detail=f"Conversation '{conversation_id}' not found"
            )
        with scan_lock:
            changes = service.enrich_conversation(ctx)
        return {
            "ok": True,
            "conversationId": conversation_id,
            "changesEmitted": len(changes),
            "changes": [c.to_dict() for c in changes],
        }

    @app.post("/enrich/notifications/{notification_id}")
    def enrich_single_notification(notification_id: str) -> dict[str, Any]:
        ctx = repo.get_notification_context(notification_id)
        if ctx is None:
            raise HTTPException(
                status_code=404, detail=f"Notification '{notification_id}' not found"
            )
        with scan_lock:
            changes = service.enrich_notification(ctx)
        return {
            "ok": True,
            "notificationId": notification_id,
            "changesEmitted": len(changes),
            "changes": [c.to_dict() for c in changes],
        }

    return app
