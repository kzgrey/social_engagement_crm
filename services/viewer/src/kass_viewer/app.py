from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from kass_viewer.repository import PostgresViewerRepository


_STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(
    *,
    database_url: Optional[str] = None,
    repository: Optional[PostgresViewerRepository] = None,
) -> FastAPI:
    db_url = (
        database_url
        or os.environ.get(
            "DATABASE_URL", "postgresql://kass:kass@postgres:5432/kass_crm"
        )
    )
    repo = repository or PostgresViewerRepository(db_url)
    app = FastAPI(title="kass-viewer", version="0.1.0")

    @app.get("/health")
    def health() -> dict[str, Any]:
        try:
            ok = repo.ping()
        except Exception as exc:
            raise HTTPException(
                status_code=503, detail=f"Database unreachable: {exc}"
            ) from exc
        return {"ok": ok, "service": "kass-viewer"}

    @app.get("/api/overview")
    def overview(project_id: Optional[str] = Query(default=None)) -> dict[str, Any]:
        return repo.get_overview(project_id=project_id or None)

    @app.get("/api/people")
    def people(
        project_id: Optional[str] = Query(default=None),
        q: Optional[str] = Query(default=None),
        limit: int = Query(default=200, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        items = repo.list_people(
            project_id=project_id or None,
            q=q or None,
            limit=limit,
            offset=offset,
        )
        total = (
            repo.count_people(project_id=project_id or None, q=q or None)
            if hasattr(repo, "count_people")
            else len(items)
        )
        return {"items": items, "count": len(items), "total": total, "limit": limit, "offset": offset}

    @app.get("/api/people/{person_id}")
    def person_detail(person_id: str) -> dict[str, Any]:
        detail = repo.get_person_detail(person_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Person not found")
        return detail

    @app.get("/api/identities")
    def identities(
        project_id: Optional[str] = Query(default=None),
        identity_type: Optional[str] = Query(default=None),
        q: Optional[str] = Query(default=None),
        limit: int = Query(default=200, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        items = repo.list_identities(
            project_id=project_id or None,
            identity_type=identity_type or None,
            q=q or None,
            limit=limit,
            offset=offset,
        )
        total = (
            repo.count_identities(
                project_id=project_id or None,
                identity_type=identity_type or None,
                q=q or None,
            )
            if hasattr(repo, "count_identities")
            else len(items)
        )
        return {"items": items, "count": len(items), "total": total, "limit": limit, "offset": offset}

    @app.get("/api/identities/{identity_id}")
    def identity_detail(identity_id: str) -> dict[str, Any]:
        detail = repo.get_identity_detail(identity_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Identity not found")
        return detail

    @app.get("/api/conversations")
    def conversations(
        project_id: Optional[str] = Query(default=None),
        conversation_type: Optional[str] = Query(default=None),
        has_messages: Optional[str] = Query(default=None),
        q: Optional[str] = Query(default=None),
        intent_id: Optional[str] = Query(default=None),
        action_status: Optional[str] = Query(default=None),
        spam: Optional[str] = Query(default=None),
        limit: int = Query(default=200, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        items = repo.list_conversations(
            project_id=project_id or None,
            conversation_type=conversation_type or None,
            has_messages=has_messages or None,
            q=q or None,
            intent_id=intent_id or None,
            action_status=action_status or None,
            spam=spam or None,
            limit=limit,
            offset=offset,
        )
        total = (
            repo.count_conversations(
                project_id=project_id or None,
                conversation_type=conversation_type or None,
                has_messages=has_messages or None,
                q=q or None,
                intent_id=intent_id or None,
                action_status=action_status or None,
                spam=spam or None,
            )
            if hasattr(repo, "count_conversations")
            else len(items)
        )
        return {"items": items, "count": len(items), "total": total, "limit": limit, "offset": offset}

    @app.get("/api/conversations/{conversation_id}")
    def conversation_detail(conversation_id: str) -> dict[str, Any]:
        detail = repo.get_conversation_detail(conversation_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return detail

    @app.get("/api/notifications")
    def notifications(
        project_id: Optional[str] = Query(default=None),
        notification_type: Optional[str] = Query(default=None),
        read_state: Optional[str] = Query(default=None),
        q: Optional[str] = Query(default=None),
        intent_id: Optional[str] = Query(default=None),
        limit: int = Query(default=200, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        items = repo.list_notifications(
            project_id=project_id or None,
            notification_type=notification_type or None,
            read_state=read_state or None,
            q=q or None,
            intent_id=intent_id or None,
            limit=limit,
            offset=offset,
        )
        total = (
            repo.count_notifications(
                project_id=project_id or None,
                notification_type=notification_type or None,
                read_state=read_state or None,
                q=q or None,
                intent_id=intent_id or None,
            )
            if hasattr(repo, "count_notifications")
            else len(items)
        )
        return {"items": items, "count": len(items), "total": total, "limit": limit, "offset": offset}

    @app.get("/api/notifications/{notification_id}")
    def notification_detail(notification_id: str) -> dict[str, Any]:
        detail = repo.get_notification_detail(notification_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="Notification not found")
        return detail

    @app.get("/api/mentions")
    def mentions(
        project_id: Optional[str] = Query(default=None),
        identity_type: Optional[str] = Query(default=None),
        q: Optional[str] = Query(default=None),
        limit: int = Query(default=200, ge=1, le=1000),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        items = repo.list_mentions(
            project_id=project_id or None,
            identity_type=identity_type or None,
            q=q or None,
            limit=limit,
            offset=offset,
        )
        total = (
            repo.count_mentions(
                project_id=project_id or None,
                identity_type=identity_type or None,
                q=q or None,
            )
            if hasattr(repo, "count_mentions")
            else len(items)
        )
        return {"items": items, "count": len(items), "total": total, "limit": limit, "offset": offset}

    @app.get("/api/events")
    def events(project_id: Optional[str] = Query(default=None)) -> dict[str, Any]:
        items = repo.list_events(project_id=project_id or None)
        return {"items": items, "count": len(items)}

    @app.get("/api/captures")
    def captures(
        project_id: Optional[str] = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        items = repo.list_captures(project_id=project_id or None, limit=limit)
        return {"items": items, "count": len(items)}

    if _STATIC_DIR.is_dir():
        @app.get("/", include_in_schema=False)
        def index() -> FileResponse:
            return FileResponse(_STATIC_DIR / "index.html")

        app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    return app
