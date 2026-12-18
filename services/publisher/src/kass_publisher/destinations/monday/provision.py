from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
from typing import Any, Optional

from kass_publisher.destinations.monday.client import MondayApiError, MondayReadOnlyClient
from kass_publisher.destinations.monday.config import (
    DEFAULT_MONDAY_CONNECTION_ID,
    STAFF_OWNED_COLUMN_KEYS,
    MondayBoardMapping,
    MondayPublisherConfig,
)
from kass_publisher.destinations.monday.write_client import MondayWriteClient


DEFAULT_PEOPLE_BOARD_NAME = "People & Organizations"
DEFAULT_CONVERSATIONS_BOARD_NAME = "Conversations (DMs)"
DEFAULT_POSTS_BOARD_NAME = "Social Posts"
DEFAULT_NOTIFICATIONS_BOARD_NAME = "Mentions & Notifications"


@dataclass(frozen=True)
class ColumnSpec:
    logical_key: str
    title: str
    column_type: str
    defaults: Optional[dict[str, Any]] = None


PEOPLE_BOARD_GROUPS: tuple[str, ...] = (
    "Primary Owner",
    "External Contacts",
    "Organizations",
)

PEOPLE_BOARD_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("entity_type", "Entity Type", "status"),
    ("linkedin_profile", "LinkedIn Profile", "link"),
    ("primary_handle", "Primary Handle", "text"),
    ("identities_count", "Identities Count", "numbers"),
    ("relationship_notes", "Relationship Notes", "long_text"),
    ("canonical_id", "Canonical ID", "text"),
)

CONVERSATIONS_BOARD_GROUPS: tuple[str, ...] = (
    "Needs Our Reply",
    "Awaiting Their Reply",
    "Scheduled",
    "Completed / No Action",
    "Spam / Unsolicited",
)

POSTS_BOARD_GROUPS: tuple[str, ...] = (
    "Mentioned Posts",
    "Other Captured Posts",
    "Reviewed / Archived",
)

NOTIFICATIONS_BOARD_GROUPS: tuple[str, ...] = (
    "Unread Mentions",
    "Read Mentions",
    "Comments & Reposts",
    "Other Notifications",
)


def _ensure_board_schema(
    client: MondayWriteClient,
    *,
    workspace_id: str,
    board_name: str,
    group_titles: tuple[str, ...],
    column_specs: list[ColumnSpec],
    boards_cache: Optional[list[dict[str, Any]]] = None,
) -> MondayBoardMapping:
    boards = (
        boards_cache
        if boards_cache is not None
        else client.list_workspace_boards(workspace_id=workspace_id)
    )
    target_name = board_name.strip().lower()
    matched = next(
        (b for b in boards if str(b.get("name") or "").strip().lower() == target_name),
        None,
    )

    if matched is None:
        board_id = client.create_board(
            board_name=board_name.strip(),
            workspace_id=str(workspace_id),
            board_kind="public",
            empty=True,
        )
        schema = client.get_board_schema(board_id=board_id)
    else:
        board_id = str(matched["id"])
        schema = matched

    groups_by_lower = {
        str(g.get("title") or "").strip().lower(): str(g["id"])
        for g in (schema.get("groups") or [])
        if isinstance(g, dict) and g.get("id")
    }
    groups: dict[str, str] = {}
    for group_title in group_titles:
        gid = groups_by_lower.get(group_title.lower())
        if not gid:
            gid = client.create_group(board_id=board_id, group_name=group_title)
        groups[group_title] = gid

    cols_by_lower = {
        str(c.get("title") or "").strip().lower(): (
            str(c["id"]),
            str(c.get("type") or "").strip().lower(),
        )
        for c in (schema.get("columns") or [])
        if isinstance(c, dict) and c.get("id")
    }
    columns: dict[str, str] = {}
    canonical_col_id = ""
    for spec in column_specs:
        existing_col = cols_by_lower.get(spec.title.lower())
        if existing_col is not None:
            cid, existing_type = existing_col
            if existing_type and existing_type != spec.column_type.lower():
                raise MondayApiError(
                    f"Existing column '{spec.title}' on board {board_id} has type "
                    f"'{existing_type}', expected '{spec.column_type}'."
                )
        else:
            try:
                created = client.create_column(
                    board_id=board_id,
                    title=spec.title,
                    column_type=spec.column_type,
                    defaults=spec.defaults,
                )
            except MondayApiError as exc:
                if (
                    spec.column_type.lower() == "board_relation"
                    and "not supported yet in the api" in str(exc).lower()
                ):
                    target_ids = (spec.defaults or {}).get("boardIds") or []
                    logging.getLogger(__name__).warning(
                        "Skipping unsupported API creation of Connect Boards column '%s' on "
                        "board '%s' (%s). Add it manually in Monday UI linking board(s) %s, "
                        "then re-run --provision-workspace --write-config to record its column ID.",
                        spec.title,
                        board_name,
                        board_id,
                        target_ids,
                    )
                    continue
                raise
            cid = str(created["id"])
        if spec.logical_key == "canonical_id":
            canonical_col_id = cid
        if spec.logical_key not in STAFF_OWNED_COLUMN_KEYS:
            columns[spec.logical_key] = cid

    return MondayBoardMapping(
        board_id=board_id,
        canonical_id_column_id=canonical_col_id,
        groups=groups,
        columns=columns,
    )


def ensure_people_board(
    client: MondayWriteClient,
    *,
    workspace_id: str,
    board_name: str = DEFAULT_PEOPLE_BOARD_NAME,
    boards_cache: Optional[list[dict[str, Any]]] = None,
) -> MondayBoardMapping:
    """Idempotently find or create the People & Organizations board in `workspace_id`."""
    specs = [
        ColumnSpec(logical_key=k, title=t, column_type=ct)
        for k, t, ct in PEOPLE_BOARD_COLUMNS
    ]
    return _ensure_board_schema(
        client,
        workspace_id=workspace_id,
        board_name=board_name,
        group_titles=PEOPLE_BOARD_GROUPS,
        column_specs=specs,
        boards_cache=boards_cache,
    )


def ensure_conversations_board(
    client: MondayWriteClient,
    *,
    workspace_id: str,
    board_name: str = DEFAULT_CONVERSATIONS_BOARD_NAME,
    people_board_id: Optional[str] = None,
    boards_cache: Optional[list[dict[str, Any]]] = None,
) -> MondayBoardMapping:
    """Idempotently find or create the Conversations (DMs) board in `workspace_id`."""
    specs: list[ColumnSpec] = []
    if people_board_id:
        specs.append(
            ColumnSpec(
                "participants",
                "Participants",
                "board_relation",
                defaults={"boardIds": [int(people_board_id)], "allowMultipleItems": True},
            )
        )
    specs.extend(
        [
            ColumnSpec("intent_category", "Intent Category", "status"),
            ColumnSpec("intents", "Intents", "dropdown"),
            ColumnSpec("other_intent_details", "Other Intent Details", "long_text"),
            ColumnSpec("action_owner", "Action Owner", "status"),
            ColumnSpec("action_status", "Action Status", "status"),
            ColumnSpec("action_summary", "Action Summary", "long_text"),
            ColumnSpec("action_due", "Action Due", "date"),
            ColumnSpec("is_spam", "Is Spam", "checkbox"),
            ColumnSpec("spam_reason", "Spam Reason", "text"),
            ColumnSpec("event", "Event", "text"),
            ColumnSpec("draft_reply", "Draft Reply", "long_text"),
            ColumnSpec("initial_contact", "Initial Contact", "date"),
            ColumnSpec("latest_activity", "Latest Activity", "date"),
            ColumnSpec("message_count", "Message Count", "numbers"),
            ColumnSpec("thread_link", "Thread Link / ID", "link"),
            ColumnSpec("assigned_staff", "Assigned Staff", "people"),
            ColumnSpec("staff_status", "Staff Status", "status"),
            ColumnSpec("staff_notes", "Staff Notes", "long_text"),
            ColumnSpec("canonical_id", "Canonical ID", "text"),
        ]
    )
    return _ensure_board_schema(
        client,
        workspace_id=workspace_id,
        board_name=board_name,
        group_titles=CONVERSATIONS_BOARD_GROUPS,
        column_specs=specs,
        boards_cache=boards_cache,
    )


def ensure_posts_board(
    client: MondayWriteClient,
    *,
    workspace_id: str,
    board_name: str = DEFAULT_POSTS_BOARD_NAME,
    people_board_id: Optional[str] = None,
    boards_cache: Optional[list[dict[str, Any]]] = None,
) -> MondayBoardMapping:
    """Idempotently find or create the Social Posts board in `workspace_id`."""
    specs: list[ColumnSpec] = []
    if people_board_id:
        specs.extend(
            [
                ColumnSpec(
                    "post_author",
                    "Post Author",
                    "board_relation",
                    defaults={"boardIds": [int(people_board_id)], "allowMultipleItems": False},
                ),
                ColumnSpec(
                    "commenters",
                    "Commenters",
                    "board_relation",
                    defaults={"boardIds": [int(people_board_id)], "allowMultipleItems": True},
                ),
                ColumnSpec(
                    "mentioned_entities",
                    "Mentioned Entities",
                    "board_relation",
                    defaults={"boardIds": [int(people_board_id)], "allowMultipleItems": True},
                ),
            ]
        )
    specs.extend(
        [
            ColumnSpec("post_content", "Post Content", "long_text"),
            ColumnSpec("intent_category", "Intent Category", "status"),
            ColumnSpec("intents", "Intents", "dropdown"),
            ColumnSpec("other_intent_details", "Other Intent Details", "long_text"),
            ColumnSpec("is_spam", "Is Spam", "checkbox"),
            ColumnSpec("action_owner", "Action Owner", "status"),
            ColumnSpec("action_status", "Action Status", "status"),
            ColumnSpec("post_url", "Post URL", "link"),
            ColumnSpec("posted_at", "Posted At", "date"),
            ColumnSpec("comments_count", "Comments", "numbers"),
            ColumnSpec("mentions_count", "Mentions", "numbers"),
            ColumnSpec("assigned_staff", "Assigned Staff", "people"),
            ColumnSpec("staff_status", "Staff Status", "status"),
            ColumnSpec("canonical_id", "Canonical ID", "text"),
        ]
    )
    return _ensure_board_schema(
        client,
        workspace_id=workspace_id,
        board_name=board_name,
        group_titles=POSTS_BOARD_GROUPS,
        column_specs=specs,
        boards_cache=boards_cache,
    )


def ensure_notifications_board(
    client: MondayWriteClient,
    *,
    workspace_id: str,
    board_name: str = DEFAULT_NOTIFICATIONS_BOARD_NAME,
    people_board_id: Optional[str] = None,
    posts_board_id: Optional[str] = None,
    boards_cache: Optional[list[dict[str, Any]]] = None,
) -> MondayBoardMapping:
    """Idempotently find or create the Mentions & Notifications board in `workspace_id`."""
    specs: list[ColumnSpec] = [
        ColumnSpec("notification_type", "Notification Type", "status"),
        ColumnSpec("read_state", "Read State", "status"),
    ]
    if people_board_id:
        specs.extend(
            [
                ColumnSpec(
                    "actor",
                    "Actor",
                    "board_relation",
                    defaults={"boardIds": [int(people_board_id)], "allowMultipleItems": False},
                ),
                ColumnSpec(
                    "mentioned_entity",
                    "Mentioned Entity",
                    "board_relation",
                    defaults={"boardIds": [int(people_board_id)], "allowMultipleItems": True},
                ),
            ]
        )
    if posts_board_id:
        specs.append(
            ColumnSpec(
                "source_post",
                "Source Post",
                "board_relation",
                defaults={"boardIds": [int(posts_board_id)], "allowMultipleItems": False},
            )
        )
    specs.extend(
        [
            ColumnSpec("notification_intents", "Notification Intents", "dropdown"),
            ColumnSpec("action_status", "Action Status", "status"),
            ColumnSpec("is_spam", "Is Spam", "checkbox"),
            ColumnSpec("context_snippet", "Context / Snippet", "long_text"),
            ColumnSpec("occurred_at", "Occurred At", "date"),
            ColumnSpec("target_link", "Target Link", "link"),
            ColumnSpec("assigned_staff", "Assigned Staff", "people"),
            ColumnSpec("staff_status", "Staff Status", "status"),
            ColumnSpec("canonical_id", "Canonical ID", "text"),
        ]
    )
    return _ensure_board_schema(
        client,
        workspace_id=workspace_id,
        board_name=board_name,
        group_titles=NOTIFICATIONS_BOARD_GROUPS,
        column_specs=specs,
        boards_cache=boards_cache,
    )


def ensure_content_workspace(
    client: MondayWriteClient,
    *,
    workspace_id: str,
    project_id: str,
    destination_connection_id: str = DEFAULT_MONDAY_CONNECTION_ID,
    output_config_path: Optional[Path] = None,
) -> MondayPublisherConfig:
    """Provision all 4 Monday Content Workspace boards in dependency order and optionally save mapping JSON."""
    existing_boards = client.list_workspace_boards(workspace_id=workspace_id)
    people_map = ensure_people_board(
        client, workspace_id=workspace_id, boards_cache=existing_boards
    )
    conv_map = ensure_conversations_board(
        client,
        workspace_id=workspace_id,
        people_board_id=people_map.board_id,
        boards_cache=existing_boards,
    )
    posts_map = ensure_posts_board(
        client,
        workspace_id=workspace_id,
        people_board_id=people_map.board_id,
        boards_cache=existing_boards,
    )
    notif_map = ensure_notifications_board(
        client,
        workspace_id=workspace_id,
        people_board_id=people_map.board_id,
        posts_board_id=posts_map.board_id,
        boards_cache=existing_boards,
    )

    cfg = MondayPublisherConfig(
        project_id=project_id,
        destination_connection_id=destination_connection_id,
        workspace_id=str(workspace_id),
        people=people_map,
        conversations=conv_map,
        posts=posts_map,
        notifications=notif_map,
    )
    if output_config_path is not None:
        cfg.save_to_file(output_config_path)
    return cfg


def validate_workspace_config(
    client: MondayReadOnlyClient | MondayWriteClient,
    config: MondayPublisherConfig,
) -> dict[str, Any]:
    """Validate configured board, group, and column mappings against live Monday schemas."""
    board_entries = (
        ("people", config.people),
        ("conversations", config.conversations),
        ("posts", config.posts),
        ("notifications", config.notifications),
    )
    report_boards: dict[str, Any] = {}
    all_ok = True
    configured_count = 0

    for section_name, mapping in board_entries:
        if not mapping.board_id:
            report_boards[section_name] = {
                "status": "unconfigured",
                "board_id": "",
                "errors": [],
                "warnings": ["Board ID not configured."],
            }
            continue

        configured_count += 1
        errors: list[str] = []
        warnings: list[str] = []
        try:
            if isinstance(client, MondayReadOnlyClient):
                schema = client.inspect_board(mapping.board_id, item_limit=1)
            else:
                schema = client.get_board_schema(board_id=mapping.board_id)
        except MondayApiError as exc:
            all_ok = False
            report_boards[section_name] = {
                "status": "missing_or_inaccessible",
                "board_id": mapping.board_id,
                "errors": [str(exc)],
                "warnings": [],
            }
            continue

        live_groups = {
            str(g.get("id")): str(g.get("title") or "")
            for g in (schema.get("groups") or [])
            if isinstance(g, dict) and g.get("id")
        }
        live_cols = {
            str(c.get("id")): c
            for c in (schema.get("columns") or [])
            if isinstance(c, dict) and c.get("id")
        }

        if not mapping.canonical_id_column_id:
            warnings.append("canonical_id_column_id is not set (name fallback only).")
        elif mapping.canonical_id_column_id not in live_cols:
            errors.append(
                f"canonical_id_column_id '{mapping.canonical_id_column_id}' not found on board {mapping.board_id}."
            )

        for grp_title, grp_id in mapping.groups.items():
            if grp_id not in live_groups:
                errors.append(
                    f"Group '{grp_title}' (id={grp_id}) not found on board {mapping.board_id}."
                )

        discovered_labels: dict[str, list[str]] = {}
        for logical_key, col_id in mapping.columns.items():
            if col_id not in live_cols:
                errors.append(
                    f"Column '{logical_key}' (id={col_id}) not found on board {mapping.board_id}."
                )
            else:
                lbls = live_cols[col_id].get("labels") or []
                if lbls:
                    discovered_labels[logical_key] = list(lbls)

        if errors:
            all_ok = False
        report_boards[section_name] = {
            "status": "valid" if not errors else "invalid",
            "board_id": mapping.board_id,
            "board_name": schema.get("name"),
            "errors": errors,
            "warnings": warnings,
            "labels": discovered_labels,
        }

    if configured_count == 0:
        all_ok = False
    return {
        "ok": all_ok,
        "workspace_id": config.workspace_id,
        "configured_boards": configured_count,
        "boards": report_boards,
    }
