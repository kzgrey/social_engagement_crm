from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import logging
import os
import sys
from typing import Any, Optional
from urllib.parse import urlparse
import uuid

from kass_canonical import PublishingReference
from kass_contracts import ChangeOperation, PublishingStatus, load_repo_env
from kass_publisher.destinations.monday.client import DEFAULT_MONDAY_API_VERSION, load_env_token
from kass_publisher.destinations.monday.config import (
    DEFAULT_MONDAY_CONNECTION_ID,
    DEFAULT_SANDBOX_WORKSPACE_ID,
    STAFF_OWNED_COLUMN_KEYS,
    MondayBoardMapping,
    resolve_publish_project_id,
)
from kass_publisher.destinations.monday.provision import (
    DEFAULT_PEOPLE_BOARD_NAME,
    ensure_people_board,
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
        elif logical_key in ("entity_type", "read_state", "action_owner", "action_status", "intent_category"):
            text_val = str(value).strip()
            if text_val:
                mapped[col_id] = {"label": text_val}
        else:
            text_val = str(value).strip()
            if text_val:
                mapped[col_id] = text_val
    return mapped


class MondaySingleBoardAdapter(DestinationAdapter):
    """Milestone 1 DestinationAdapter for live single-board create/update/reconcile smoke tests."""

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


def plan_dry_run(
    *,
    repo: PostgresPublishingRepository,
    destination_connection_id: str,
    stage: str = "all",
    limit: int = 25,
    entity_id: Optional[str] = None,
) -> dict[str, Any]:
    """Read single-project snapshots and compute exact Monday payloads without any writes."""
    snapshots = repo.fetch_snapshots(stage=stage, limit=limit, entity_id=entity_id)
    items: list[dict[str, Any]] = []
    counts = {"create": 0, "update": 0, "skip": 0}

    for snap in snapshots:
        existing_ref = repo.get_reference(
            destination_connection_id, snap.entity_type, snap.entity_id
        )
        if existing_ref is None:
            op = "create"
            target_rev = 1
        elif existing_ref.payload_sha256 == snap.payload_sha256:
            op = "skip"
            target_rev = existing_ref.last_published_revision
        else:
            op = "update"
            target_rev = existing_ref.last_published_revision + 1
        counts[op] += 1
        items.append(
            {
                "entityType": snap.entity_type,
                "entityId": snap.entity_id,
                "operation": op,
                "targetRevision": target_rev,
                "existingExternalId": (
                    existing_ref.destination_external_id if existing_ref else None
                ),
                "itemName": snap.item_name,
                "groupHint": snap.group_hint,
                "payloadSha256": snap.payload_sha256,
                "mondayPayload": {
                    "item_name": snap.item_name,
                    "group_hint": snap.group_hint,
                    "fields": snap.fields,
                    "updatesCount": len(snap.updates),
                },
            }
        )

    return {
        "ok": True,
        "dryRun": True,
        "destinationConnectionId": destination_connection_id,
        "stage": stage,
        "scanned": len(snapshots),
        "wouldCreate": counts["create"],
        "wouldUpdate": counts["update"],
        "wouldSkip": counts["skip"],
        "items": items,
    }


def run_smoke_publish(
    *,
    repo: PostgresPublishingRepository,
    client: MondayWriteClient,
    board_id: str,
    destination_connection_id: str = DEFAULT_MONDAY_CONNECTION_ID,
    stage: str = "people",
    limit: int = 1,
    entity_id: Optional[str] = None,
    canonical_id_column_id: str = "",
    group_id: str = "",
    mapping: Optional[MondayBoardMapping] = None,
    force: bool = False,
    published_only: bool = False,
) -> dict[str, Any]:
    """Execute live single-board publish using PublisherService reconciliation."""
    started_at = datetime.now(timezone.utc)
    if published_only and stage == "people" and not entity_id:
        known_ids = repo.list_published_entity_ids(
            destination_connection_id=destination_connection_id,
            entity_types=("Person", "OrganizationIdentity"),
        )
        snapshots = repo.fetch_people_snapshots(limit=limit, entity_ids=known_ids)
    else:
        snapshots = repo.fetch_snapshots(stage=stage, limit=limit, entity_id=entity_id)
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
        if existing_ref is not None and not force and existing_ref.payload_sha256 == snap.payload_sha256:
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
        started_at=started_at,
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


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        force=True,
    )


def main(argv: list[str] | None = None) -> int:
    load_repo_env()
    parser = argparse.ArgumentParser(
        description=(
            "Monday.com Publisher CLI (strictly bound to single MONDAY_PUBLISH_PROJECT_ID). "
            "Supports --dry-run preview and Milestone 1 Sandbox smoke publishing."
        )
    )
    parser.add_argument(
        "--database-url",
        default=os.environ.get(
            "DATABASE_URL", "postgresql://kass:kass@127.0.0.1:5432/kass_crm"
        ),
        help="PostgreSQL connection URL",
    )
    parser.add_argument(
        "--stage",
        default="all",
        choices=("all", "people", "conversations", "posts", "notifications"),
        help="Entity stage to inspect/publish (default: all)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=25,
        help="Maximum entities to inspect or publish (default: 25, 0 for all)",
    )
    parser.add_argument(
        "--entity-id",
        default="",
        help="Optional specific canonical entity ID to inspect or publish",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview planned Monday.com payloads without writing to Monday.com or PostgreSQL",
    )
    parser.add_argument(
        "--smoke-board-id",
        default="",
        help="Optional Monday Sandbox board ID for Milestone 1 live create/reconcile smoke test",
    )
    parser.add_argument(
        "--smoke-canonical-column",
        default="",
        help="Optional Monday board column ID storing Canonical ID for items_page_by_column_values reconciliation",
    )
    parser.add_argument(
        "--smoke-group-id",
        default="",
        help="Optional Monday group ID on the smoke test board",
    )
    parser.add_argument(
        "--provision-people-board",
        action="store_true",
        help=(
            "Create or reuse the 'People & Organizations' board with full columns/groups in "
            "--workspace-id and publish --stage people records into it"
        ),
    )
    parser.add_argument(
        "--workspace-id",
        default=os.environ.get("MONDAY_WORKSPACE_ID", "").strip() or DEFAULT_SANDBOX_WORKSPACE_ID,
        help=f"Monday workspace ID for --provision-people-board (default: {DEFAULT_SANDBOX_WORKSPACE_ID} Sandbox)",
    )
    parser.add_argument(
        "--board-name",
        default=DEFAULT_PEOPLE_BOARD_NAME,
        help=f"Board name for --provision-people-board (default: '{DEFAULT_PEOPLE_BOARD_NAME}')",
    )
    parser.add_argument(
        "--connection-id",
        default=os.environ.get("MONDAY_DESTINATION_CONNECTION_ID", DEFAULT_MONDAY_CONNECTION_ID),
        help="Destination connection key in publishing.publishing_references",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing Monday items (including the 'Item' name column) even if payload_sha256 matches",
    )
    parser.add_argument(
        "--published-only",
        action="store_true",
        help="Update only entities already recorded in publishing.publishing_references for --connection-id",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("LOG_LEVEL", "INFO"),
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Logging verbosity on stderr (default: INFO)",
    )
    args = parser.parse_args(argv)
    _configure_logging(args.log_level)

    try:
        project_id = resolve_publish_project_id()
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    repo = PostgresPublishingRepository(args.database_url, project_id=project_id)
    if args.dry_run:
        plan = plan_dry_run(
            repo=repo,
            destination_connection_id=args.connection_id,
            stage=args.stage,
            limit=max(0, args.limit),
            entity_id=args.entity_id.strip() or None,
        )
        print(json.dumps(plan, indent=2, ensure_ascii=False))
        return 0

    if not args.provision_people_board and not args.smoke_board_id.strip():
        print(
            "Pass --dry-run to preview payloads, --provision-people-board to create/reuse "
            "a People & Organizations board and publish people, or --smoke-board-id <BOARD_ID>.",
            file=sys.stderr,
        )
        return 2

    env_tok, env_ver = load_env_token()
    token = os.environ.get("MONDAY_API_TOKEN") or os.environ.get("MONDAY_API_KEY") or env_tok
    api_ver = os.environ.get("MONDAY_API_VERSION") or env_ver or DEFAULT_MONDAY_API_VERSION
    client = MondayWriteClient(api_token=token, api_version=api_ver)

    repo.ensure_schema()
    board_mapping: Optional[MondayBoardMapping] = None
    target_board_id = args.smoke_board_id.strip()
    target_stage = args.stage if args.stage != "all" else "people"
    if args.provision_people_board:
        board_mapping = ensure_people_board(
            client,
            workspace_id=args.workspace_id.strip(),
            board_name=args.board_name,
        )
        target_board_id = board_mapping.board_id
        target_stage = "people"
        logger.info(
            "Using People board '%s' (board_id=%s, workspace_id=%s)",
            args.board_name,
            target_board_id,
            args.workspace_id.strip(),
        )

    summary = run_smoke_publish(
        repo=repo,
        client=client,
        board_id=target_board_id,
        destination_connection_id=args.connection_id,
        stage=target_stage,
        limit=max(0, args.limit),
        entity_id=args.entity_id.strip() or None,
        canonical_id_column_id=args.smoke_canonical_column,
        group_id=args.smoke_group_id,
        mapping=board_mapping,
        force=args.force,
        published_only=args.published_only,
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
