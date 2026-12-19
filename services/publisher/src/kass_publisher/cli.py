from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any, Optional

from kass_contracts import load_repo_env
from kass_publisher.conversation_publisher import ConversationPublisher
from kass_publisher.destinations.monday.client import DEFAULT_MONDAY_API_VERSION, load_env_token
from kass_publisher.destinations.monday.config import (
    DEFAULT_CONTENT_WORKSPACE_ID,
    DEFAULT_MONDAY_CONNECTION_ID,
    MondayBoardMapping,
    MondayPublisherConfig,
    resolve_config_file_path,
    resolve_publish_project_id,
)
from kass_publisher.destinations.monday.provision import (
    DEFAULT_PEOPLE_BOARD_NAME,
    ensure_content_workspace,
    ensure_people_board,
    validate_workspace_config,
)
from kass_publisher.destinations.monday.write_client import MondayWriteClient
from kass_publisher.notification_publisher import NotificationMentionPublisher
from kass_publisher.people_publisher import (
    MondaySingleBoardAdapter,
    PeoplePublisher,
    _normalize_http_url,
    build_monday_column_values,
    execute_board_sync,
)
from kass_publisher.post_publisher import PostPublisher
from kass_publisher.postgres_repository import PostgresPublishingRepository, PublishEntityPayload


logger = logging.getLogger(__name__)

__all__ = [
    "ConversationPublisher",
    "MondaySingleBoardAdapter",
    "NotificationMentionPublisher",
    "PeoplePublisher",
    "PostPublisher",
    "_normalize_http_url",
    "build_monday_column_values",
    "main",
    "plan_dry_run",
    "run_smoke_publish",
]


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
    if stage == "people" and mapping is not None:
        return PeoplePublisher(
            repo=repo,
            client=client,
            mapping=mapping,
            destination_connection_id=destination_connection_id,
            group_id=group_id,
        ).sync(
            limit=limit,
            entity_id=entity_id,
            force=force,
            published_only=published_only,
        )

    if published_only and stage == "people" and not entity_id:
        known_ids = repo.list_published_entity_ids(
            destination_connection_id=destination_connection_id,
            entity_types=("Person", "OrganizationIdentity"),
        )
        snapshots = repo.fetch_people_snapshots(limit=limit, entity_ids=known_ids)
    else:
        snapshots = repo.fetch_snapshots(stage=stage, limit=limit, entity_id=entity_id)
    return execute_board_sync(
        repo=repo,
        client=client,
        board_id=board_id,
        snapshots=snapshots,
        destination_connection_id=destination_connection_id,
        stage=stage,
        canonical_id_column_id=canonical_id_column_id,
        group_id=group_id,
        mapping=mapping,
        force=force,
    )


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        force=True,
    )


def _build_monday_write_client() -> MondayWriteClient:
    env_tok, env_ver = load_env_token()
    token = os.environ.get("MONDAY_API_TOKEN") or os.environ.get("MONDAY_API_KEY") or env_tok
    api_ver = os.environ.get("MONDAY_API_VERSION") or env_ver or DEFAULT_MONDAY_API_VERSION
    return MondayWriteClient(api_token=token, api_version=api_ver)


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
        "--provision-workspace",
        action="store_true",
        help=(
            "Idempotently create or reuse all 4 Content Workspace boards (People, Conversations, "
            "Social Posts, Mentions & Notifications) with relation columns in --workspace-id"
        ),
    )
    parser.add_argument(
        "--write-config",
        default="",
        help="Optional JSON path to write provisioned Monday board/column/group mappings (project-free)",
    )
    parser.add_argument(
        "--config-file",
        default=os.environ.get("MONDAY_CONFIG_FILE", "").strip(),
        help="Optional JSON board-mapping config file (overrides env board IDs if set)",
    )
    parser.add_argument(
        "--validate-config",
        action="store_true",
        help="Validate configured Monday board/column/group mappings against the live workspace and exit",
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
        default=os.environ.get("MONDAY_WORKSPACE_ID", "").strip() or DEFAULT_CONTENT_WORKSPACE_ID,
        help=f"Monday workspace ID for provisioning (default: {DEFAULT_CONTENT_WORKSPACE_ID})",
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

    config_path = resolve_config_file_path(args.config_file)
    loaded_cfg: Optional[MondayPublisherConfig] = None
    if not args.provision_workspace or args.stage != "all":
        try:
            loaded_cfg = MondayPublisherConfig.from_env(
                project_id=project_id,
                config_path=config_path,
            )
        except ValueError as exc:
            print(f"Configuration error: {exc}", file=sys.stderr)
            return 2

    if args.validate_config:
        assert loaded_cfg is not None
        client = _build_monday_write_client()
        validation = validate_workspace_config(client, loaded_cfg)
        print(json.dumps(validation, indent=2, ensure_ascii=False))
        return 0 if validation["ok"] else 1

    has_people_mapping = bool(loaded_cfg and loaded_cfg.people.board_id and args.stage == "people")
    has_conversations_mapping = bool(
        loaded_cfg and loaded_cfg.conversations.board_id and args.stage == "conversations"
    )
    has_posts_mapping = bool(loaded_cfg and loaded_cfg.posts.board_id and args.stage == "posts")
    has_notifications_mapping = bool(
        loaded_cfg and loaded_cfg.notifications.board_id and args.stage == "notifications"
    )
    has_all_mapping = bool(
        loaded_cfg
        and args.stage == "all"
        and not args.provision_workspace
        and any(
            m.board_id
            for m in (
                loaded_cfg.people,
                loaded_cfg.conversations,
                loaded_cfg.posts,
                loaded_cfg.notifications,
            )
        )
    )
    if (
        not args.provision_workspace
        and not args.provision_people_board
        and not args.smoke_board_id.strip()
        and not has_people_mapping
        and not has_conversations_mapping
        and not has_posts_mapping
        and not has_notifications_mapping
        and not has_all_mapping
    ):
        print(
            "Pass --dry-run to preview payloads, --provision-workspace to provision all 4 Content "
            "Workspace boards, --validate-config to verify mappings, --provision-people-board to "
            "create/reuse 'People & Organizations' and publish people, --config-file with --stage "
            "people|conversations|posts|notifications|all, or --smoke-board-id <BOARD_ID>.",
            file=sys.stderr,
        )
        return 2

    client = _build_monday_write_client()

    write_config_path = Path(args.write_config.strip()) if args.write_config.strip() else None
    if args.provision_workspace:
        workspace_cfg = ensure_content_workspace(
            client,
            workspace_id=args.workspace_id.strip(),
            project_id=project_id,
            destination_connection_id=args.connection_id,
            output_config_path=write_config_path,
        )
        if args.stage not in ("people", "conversations", "posts", "notifications"):
            out: dict[str, Any] = {
                "ok": True,
                "provisionedWorkspace": True,
                "workspaceId": workspace_cfg.workspace_id,
                "configFile": str(write_config_path) if write_config_path else None,
                "config": workspace_cfg.to_dict(),
            }
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 0
        loaded_cfg = workspace_cfg

    repo.ensure_schema()
    eff_limit = max(0, args.limit)
    eff_entity_id = args.entity_id.strip() or None

    if has_all_mapping and not args.smoke_board_id.strip() and not args.provision_people_board:
        assert loaded_cfg is not None
        stages_out: dict[str, Any] = {}
        people_map = loaded_cfg.people if loaded_cfg.people.board_id else None
        posts_map = loaded_cfg.posts if loaded_cfg.posts.board_id else None
        if people_map is not None:
            stages_out["people"] = PeoplePublisher(
                repo=repo,
                client=client,
                mapping=people_map,
                destination_connection_id=args.connection_id,
            ).sync(
                limit=eff_limit,
                entity_id=eff_entity_id,
                force=args.force,
                published_only=args.published_only,
            )
        if loaded_cfg.conversations.board_id:
            stages_out["conversations"] = ConversationPublisher(
                repo=repo,
                client=client,
                conversations_mapping=loaded_cfg.conversations,
                people_mapping=people_map,
                destination_connection_id=args.connection_id,
            ).sync(
                limit=eff_limit,
                entity_id=eff_entity_id,
                force=args.force,
                published_only=args.published_only,
            )
        if posts_map is not None:
            stages_out["posts"] = PostPublisher(
                repo=repo,
                client=client,
                posts_mapping=posts_map,
                people_mapping=people_map,
                destination_connection_id=args.connection_id,
            ).sync(
                limit=eff_limit,
                entity_id=eff_entity_id,
                force=args.force,
                published_only=args.published_only,
            )
        if loaded_cfg.notifications.board_id:
            stages_out["notifications"] = NotificationMentionPublisher(
                repo=repo,
                client=client,
                notifications_mapping=loaded_cfg.notifications,
                people_mapping=people_map,
                posts_mapping=posts_map,
                destination_connection_id=args.connection_id,
            ).sync(
                limit=eff_limit,
                entity_id=eff_entity_id,
                force=args.force,
                published_only=args.published_only,
            )
        all_ok = all(bool(s.get("ok")) for s in stages_out.values())
        combined = {
            "ok": all_ok,
            "dryRun": False,
            "destinationConnectionId": args.connection_id,
            "stage": "all",
            "stages": stages_out,
        }
        print(json.dumps(combined, indent=2, ensure_ascii=False))
        return 0 if all_ok else 1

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
    elif loaded_cfg is not None and args.stage == "conversations" and loaded_cfg.conversations.board_id:
        summary = ConversationPublisher(
            repo=repo,
            client=client,
            conversations_mapping=loaded_cfg.conversations,
            people_mapping=loaded_cfg.people if loaded_cfg.people.board_id else None,
            destination_connection_id=args.connection_id,
            group_id=args.smoke_group_id,
        ).sync(
            limit=eff_limit,
            entity_id=eff_entity_id,
            force=args.force,
            published_only=args.published_only,
        )
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0 if summary["ok"] else 1
    elif loaded_cfg is not None and args.stage == "posts" and loaded_cfg.posts.board_id:
        summary = PostPublisher(
            repo=repo,
            client=client,
            posts_mapping=loaded_cfg.posts,
            people_mapping=loaded_cfg.people if loaded_cfg.people.board_id else None,
            destination_connection_id=args.connection_id,
            group_id=args.smoke_group_id,
        ).sync(
            limit=eff_limit,
            entity_id=eff_entity_id,
            force=args.force,
            published_only=args.published_only,
        )
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0 if summary["ok"] else 1
    elif (
        loaded_cfg is not None
        and args.stage == "notifications"
        and loaded_cfg.notifications.board_id
    ):
        summary = NotificationMentionPublisher(
            repo=repo,
            client=client,
            notifications_mapping=loaded_cfg.notifications,
            people_mapping=loaded_cfg.people if loaded_cfg.people.board_id else None,
            posts_mapping=loaded_cfg.posts if loaded_cfg.posts.board_id else None,
            destination_connection_id=args.connection_id,
            group_id=args.smoke_group_id,
        ).sync(
            limit=eff_limit,
            entity_id=eff_entity_id,
            force=args.force,
            published_only=args.published_only,
        )
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0 if summary["ok"] else 1
    elif loaded_cfg is not None and args.stage == "people" and loaded_cfg.people.board_id:
        board_mapping = loaded_cfg.people
        target_board_id = board_mapping.board_id
        target_stage = "people"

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
