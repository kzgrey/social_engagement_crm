from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Optional
from urllib.parse import urlparse
import uuid

from kass_canonical import PublishingReference
from kass_contracts import ChangeOperation, PublishingStatus
from kass_publisher.destinations.monday.config import (
    DEFAULT_MONDAY_CONNECTION_ID,
    STAFF_OWNED_COLUMN_KEYS,
    MondayBoardMapping,
)
from kass_publisher.destinations.monday.write_client import MondayWriteClient
from kass_publisher.postgres_repository import PostgresPublishingRepository, PublishEntityPayload
from kass_publisher.reconciliation import DestinationAdapter, PublisherService


logger = logging.getLogger(__name__)


def _normalize_http_url(raw_url: Any) -> Optional[str]:
    text = str(raw_url or "").strip()
    if not text or any(ch.isspace() for ch in text):
        return None
    if text.startswith(("www.linkedin.com/", "linkedin.com/")):
        text = f"https://{text}"
    parsed = urlparse(text)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return text


def build_monday_column_values(
    payload: PublishEntityPayload,
    mapping: Optional[MondayBoardMapping] = None,
) -> dict[str, Any]:
    """Build Monday-compatible column values for `payload` without project/staff fields."""
    col_map = mapping.columns if mapping is not None else {}
    raw_fields = {
        k: v
        for k, v in payload.fields.items()
        if k not in STAFF_OWNED_COLUMN_KEYS and k not in ("project", "project_id", "account")
    }
    if not col_map:
        out: dict[str, Any] = {}
        if mapping and mapping.canonical_id_column_id and raw_fields.get("canonical_id"):
            out[mapping.canonical_id_column_id] = str(raw_fields["canonical_id"])
        return out

    display_name = (payload.item_name or "").strip()[:255]
    mapped: dict[str, Any] = {}
    for logical_key, value in raw_fields.items():
        if value is None:
            continue
        col_id = col_map.get(logical_key)
        if not col_id:
            continue
        if isinstance(value, bool):
            mapped[col_id] = {"checked": "true"} if value else {}
        elif isinstance(value, list):
            clean = [str(x) for x in value if x is not None and str(x).strip()]
            if clean:
                mapped[col_id] = {"labels": clean}
        elif logical_key in ("linkedin_profile", "thread_link", "post_url", "target_link"):
            url_str = _normalize_http_url(value)
            if url_str:
                mapped[col_id] = {"url": url_str, "text": display_name or url_str[:255]}
        elif logical_key in (
            "entity_type",
            "read_state",
            "action_owner",
            "action_status",
            "intent_category",
        ):
            text_val = str(value).strip()
            if text_val:
                mapped[col_id] = {"label": text_val}
        else:
            text_val = str(value).strip()
            if text_val:
                mapped[col_id] = text_val
    return mapped


class MondaySingleBoardAdapter(DestinationAdapter):
    """DestinationAdapter mapping canonical snapshots to a single Monday.com board."""

    def __init__(
        self,
        *,
        client: MondayWriteClient,
        board_id: str,
        payloads: dict[tuple[str, str], PublishEntityPayload],
        canonical_id_column_id: str = "",
        group_id: str = "",
        mapping: Optional[MondayBoardMapping] = None,
    ) -> None:
        self.client = client
        self.board_id = str(board_id)
        self.payloads = payloads
        self.mapping = mapping
        self.canonical_id_column_id = (
            canonical_id_column_id.strip()
            or (mapping.canonical_id_column_id.strip() if mapping else "")
        )
        self.group_id = group_id.strip() or None

    def find_existing_id(self, entity_type: str, entity_id: str) -> str | None:
        if self.canonical_id_column_id:
            return self.client.find_item_by_column_value(
                board_id=self.board_id,
                column_id=self.canonical_id_column_id,
                value=entity_id,
            )
        payload = self.payloads.get((entity_type, entity_id))
        if payload is not None:
            return self.client.find_item_by_name(
                board_id=self.board_id,
                item_name=payload.item_name[:255],
            )
        return None

    def _col_values(self, payload: PublishEntityPayload) -> dict[str, Any]:
        if self.mapping is not None and self.mapping.columns:
            return build_monday_column_values(payload, self.mapping)
        if not self.canonical_id_column_id:
            return {}
        return {self.canonical_id_column_id: str(payload.entity_id)}

    def _group_id_for(self, payload: PublishEntityPayload) -> Optional[str]:
        if self.mapping is not None and payload.group_hint:
            mapped_gid = self.mapping.groups.get(payload.group_hint)
            if mapped_gid:
                return mapped_gid
        return self.group_id

    def create_record(self, entity_type: str, entity_id: str, revision: int) -> str:
        payload = self.payloads[(entity_type, entity_id)]
        col_vals = self._col_values(payload)
        safe_name = (payload.item_name or entity_id).strip()[:255] or entity_id
        return self.client.create_item(
            board_id=self.board_id,
            item_name=safe_name,
            group_id=self._group_id_for(payload),
            column_values=col_vals or None,
            create_labels_if_missing=bool(self.mapping and self.mapping.columns),
        )

    def update_record(
        self, external_id: str, entity_type: str, entity_id: str, revision: int
    ) -> None:
        payload = self.payloads[(entity_type, entity_id)]
        safe_name = (payload.item_name or "").strip()[:255]
        if safe_name:
            self.client.change_item_name(
                board_id=self.board_id,
                item_id=external_id,
                item_name=safe_name,
            )
        col_vals = self._col_values(payload)
        if col_vals:
            self.client.change_multiple_column_values(
                board_id=self.board_id,
                item_id=external_id,
                column_values=col_vals,
                create_labels_if_missing=bool(self.mapping and self.mapping.columns),
            )
        target_group = self._group_id_for(payload)
        if target_group:
            self.client.move_item_to_group(item_id=external_id, group_id=target_group)


def execute_board_sync(
    *,
    repo: PostgresPublishingRepository,
    client: MondayWriteClient,
    board_id: str,
    snapshots: list[PublishEntityPayload],
    destination_connection_id: str = DEFAULT_MONDAY_CONNECTION_ID,
    stage: str = "people",
    canonical_id_column_id: str = "",
    group_id: str = "",
    mapping: Optional[MondayBoardMapping] = None,
    force: bool = False,
    started_at: Optional[datetime] = None,
) -> dict[str, Any]:
    """Execute idempotent reconciliation for `snapshots` against a Monday board and log the run."""
    run_started = started_at or datetime.now(timezone.utc)
    payload_map = {(s.entity_type, s.entity_id): s for s in snapshots}
    adapter = MondaySingleBoardAdapter(
        client=client,
        board_id=board_id,
        payloads=payload_map,
        canonical_id_column_id=canonical_id_column_id,
        group_id=group_id,
        mapping=mapping,
    )
    service = PublisherService(
        destination_connection_id=destination_connection_id,
        destination_scope=f"board:{board_id}",
        adapter=adapter,
        store=repo,
    )

    created = 0
    updated = 0
    skipped = 0
    failed = 0
    errors: list[str] = []
    results_out: list[dict[str, Any]] = []

    for snap in snapshots:
        existing_ref = repo.get_reference(
            destination_connection_id, snap.entity_type, snap.entity_id
        )
        if (
            existing_ref is not None
            and not force
            and existing_ref.payload_sha256 == snap.payload_sha256
        ):
            target_rev = existing_ref.last_published_revision
            was_skip = True
        elif existing_ref is not None:
            target_rev = existing_ref.last_published_revision + 1
            was_skip = False
        else:
            target_rev = 1
            was_skip = False

        res = service.publish(
            entity_type=snap.entity_type,
            entity_id=snap.entity_id,
            revision=target_rev,
            payload_sha256=None if force else snap.payload_sha256,
        )
        if force and res.status == PublishingStatus.SUCCEEDED:
            updated_ref = repo.get_reference(
                destination_connection_id, snap.entity_type, snap.entity_id
            )
            if updated_ref is not None and updated_ref.payload_sha256 != snap.payload_sha256:
                repo.save_reference(
                    PublishingReference(
                        destination_connection_id=updated_ref.destination_connection_id,
                        entity_type=updated_ref.entity_type,
                        entity_id=updated_ref.entity_id,
                        destination_object_type=updated_ref.destination_object_type,
                        destination_scope=updated_ref.destination_scope,
                        destination_external_id=updated_ref.destination_external_id,
                        last_published_revision=updated_ref.last_published_revision,
                        last_published_at=updated_ref.last_published_at,
                        payload_sha256=snap.payload_sha256,
                    )
                )
        if res.status == PublishingStatus.FAILED:
            failed += 1
            if res.failure_reason:
                errors.append(f"{snap.entity_type}:{snap.entity_id}: {res.failure_reason}")
        elif was_skip:
            skipped += 1
        elif res.operation == ChangeOperation.CREATE:
            created += 1
        else:
            updated += 1
        results_out.append(res.to_dict())

    completed_at = datetime.now(timezone.utc)
    summary = {
        "ok": failed == 0,
        "dryRun": False,
        "boardId": str(board_id),
        "destinationConnectionId": destination_connection_id,
        "stage": stage,
        "scanned": len(snapshots),
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "failed": failed,
        "results": results_out,
    }
    repo.record_run(
        run_id=str(uuid.uuid4()),
        destination_connection_id=destination_connection_id,
        stage=stage,
        dry_run=False,
        started_at=run_started,
        completed_at=completed_at,
        scanned_count=len(snapshots),
        created_count=created,
        updated_count=updated,
        skipped_count=skipped,
        failed_count=failed,
        errors=errors,
        summary=summary,
    )
    return summary


class PeoplePublisher:
    """Synchronizes single-project Person and OrganizationIdentity entities to Monday.com."""

    def __init__(
        self,
        *,
        repo: PostgresPublishingRepository,
        client: MondayWriteClient,
        mapping: MondayBoardMapping,
        destination_connection_id: str = DEFAULT_MONDAY_CONNECTION_ID,
        group_id: str = "",
    ) -> None:
        if not mapping.board_id.strip():
            raise ValueError("People board mapping requires a non-empty board_id.")
        self.repo = repo
        self.client = client
        self.mapping = mapping
        self.destination_connection_id = destination_connection_id
        self.group_id = group_id

    def sync(
        self,
        *,
        limit: int = 25,
        entity_id: Optional[str] = None,
        force: bool = False,
        published_only: bool = False,
    ) -> dict[str, Any]:
        started_at = datetime.now(timezone.utc)
        if published_only and not entity_id:
            known_ids = self.repo.list_published_entity_ids(
                destination_connection_id=self.destination_connection_id,
                entity_types=("Person", "OrganizationIdentity"),
            )
            snapshots = self.repo.fetch_people_snapshots(limit=limit, entity_ids=known_ids)
        else:
            snapshots = self.repo.fetch_people_snapshots(limit=limit, entity_id=entity_id)
        return execute_board_sync(
            repo=self.repo,
            client=self.client,
            board_id=self.mapping.board_id,
            snapshots=snapshots,
            destination_connection_id=self.destination_connection_id,
            stage="people",
            canonical_id_column_id=self.mapping.canonical_id_column_id,
            group_id=self.group_id,
            mapping=self.mapping,
            force=force,
            started_at=started_at,
        )
