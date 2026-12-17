from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import logging
import os
import sys
from typing import Any, Optional
import uuid

from kass_contracts import ChangeOperation, PublishingStatus, load_repo_env
from kass_publisher.destinations.monday.client import DEFAULT_MONDAY_API_VERSION, load_env_token
from kass_publisher.destinations.monday.config import (
    DEFAULT_MONDAY_CONNECTION_ID,
    STAFF_OWNED_COLUMN_KEYS,
    MondayBoardMapping,
    resolve_publish_project_id,
)
from kass_publisher.destinations.monday.write_client import MondayWriteClient
from kass_publisher.postgres_repository import PostgresPublishingRepository, PublishEntityPayload
from kass_publisher.reconciliation import DestinationAdapter, PublisherService


logger = logging.getLogger(__name__)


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
            clean = [str(x) for x in value if x is not None]
            if clean:
                mapped[col_id] = {"labels": clean}
        else:
            mapped[col_id] = str(value)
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
    ) -> None:
        self.client = client
        self.board_id = str(board_id)
        self.payloads = payloads
        self.canonical_id_column_id = canonical_id_column_id.strip()
        self.group_id = group_id.strip() or None

    def find_existing_id(self, entity_type: str, entity_id: str) -> str | None:
        payload = self.payloads.get((entity_type, entity_id))
        if self.canonical_id_column_id:
            found = self.client.find_item_by_column_value(
                board_id=self.board_id,
                column_id=self.canonical_id_column_id,
                value=entity_id,
            )
            if found:
                return found
        if payload is not None:
            return self.client.find_item_by_name(
                board_id=self.board_id,
                item_name=payload.item_name,
            )
        return None

    def _col_values(self, payload: PublishEntityPayload) -> dict[str, Any]:
        if not self.canonical_id_column_id:
            return {}
        return {self.canonical_id_column_id: str(payload.entity_id)}

    def create_record(self, entity_type: str, entity_id: str, revision: int) -> str:
        payload = self.payloads[(entity_type, entity_id)]
        col_vals = self._col_values(payload)
        return self.client.create_item(
            board_id=self.board_id,
            item_name=payload.item_name,
            group_id=self.group_id,
            column_values=col_vals or None,
        )

    def update_record(
        self, external_id: str, entity_type: str, entity_id: str, revision: int
    ) -> None:
        payload = self.payloads[(entity_type, entity_id)]
        col_vals = self._col_values(payload)
        if col_vals:
            self.client.change_multiple_column_values(
                board_id=self.board_id,
                item_id=external_id,
                column_values=col_vals,
            )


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
) -> dict[str, Any]:
    """Execute Milestone 1 live throwaway Sandbox publish using PublisherService reconciliation."""
    started_at = datetime.now(timezone.utc)
    snapshots = repo.fetch_snapshots(stage=stage, limit=limit, entity_id=entity_id)
    payload_map = {(s.entity_type, s.entity_id): s for s in snapshots}
    adapter = MondaySingleBoardAdapter(
        client=client,
        board_id=board_id,
        payloads=payload_map,
        canonical_id_column_id=canonical_id_column_id,
        group_id=group_id,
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
        if existing_ref is not None and existing_ref.payload_sha256 == snap.payload_sha256:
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
            payload_sha256=snap.payload_sha256,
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
        "--connection-id",
        default=os.environ.get("MONDAY_DESTINATION_CONNECTION_ID", DEFAULT_MONDAY_CONNECTION_ID),
        help="Destination connection key in publishing.publishing_references",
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

    if not args.smoke_board_id.strip():
        print(
            "Pass --dry-run to preview payloads, or --smoke-board-id <SANDBOX_BOARD_ID> "
            "for a Milestone 1 live Sandbox smoke test.",
            file=sys.stderr,
        )
        return 2

    env_tok, env_ver = load_env_token()
    token = os.environ.get("MONDAY_API_TOKEN") or os.environ.get("MONDAY_API_KEY") or env_tok
    api_ver = os.environ.get("MONDAY_API_VERSION") or env_ver or DEFAULT_MONDAY_API_VERSION
    client = MondayWriteClient(api_token=token, api_version=api_ver)

    repo.ensure_schema()
    summary = run_smoke_publish(
        repo=repo,
        client=client,
        board_id=args.smoke_board_id.strip(),
        destination_connection_id=args.connection_id,
        stage=args.stage if args.stage != "all" else "people",
        limit=max(1, args.limit or 1),
        entity_id=args.entity_id.strip() or None,
        canonical_id_column_id=args.smoke_canonical_column,
        group_id=args.smoke_group_id,
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
