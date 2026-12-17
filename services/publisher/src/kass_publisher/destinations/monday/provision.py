from __future__ import annotations

from kass_publisher.destinations.monday.client import MondayApiError
from kass_publisher.destinations.monday.config import (
    STAFF_OWNED_COLUMN_KEYS,
    MondayBoardMapping,
)
from kass_publisher.destinations.monday.write_client import MondayWriteClient


DEFAULT_PEOPLE_BOARD_NAME = "People & Organizations"

PEOPLE_BOARD_GROUPS: tuple[str, ...] = (
    "Primary Owner",
    "External Contacts",
    "Organizations",
)

# (logical_key, Monday column title, Monday ColumnType)
PEOPLE_BOARD_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("entity_type", "Entity Type", "status"),
    ("linkedin_profile", "LinkedIn Profile", "link"),
    ("primary_handle", "Primary Handle", "text"),
    ("identities_count", "Identities Count", "numbers"),
    ("relationship_notes", "Relationship Notes", "long_text"),
    ("canonical_id", "Canonical ID", "text"),
)


def ensure_people_board(
    client: MondayWriteClient,
    *,
    workspace_id: str,
    board_name: str = DEFAULT_PEOPLE_BOARD_NAME,
) -> MondayBoardMapping:
    """Idempotently find or create the People & Organizations board in `workspace_id`."""
    boards = client.list_workspace_boards(workspace_id=workspace_id)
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
    for group_title in PEOPLE_BOARD_GROUPS:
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
    for logical_key, col_title, col_type in PEOPLE_BOARD_COLUMNS:
        existing_col = cols_by_lower.get(col_title.lower())
        if existing_col is not None:
            cid, existing_type = existing_col
            if existing_type and existing_type != col_type.lower():
                raise MondayApiError(
                    f"Existing column '{col_title}' on board {board_id} has type "
                    f"'{existing_type}', expected '{col_type}'."
                )
        else:
            created = client.create_column(
                board_id=board_id,
                title=col_title,
                column_type=col_type,
            )
            cid = str(created["id"])
        if logical_key == "canonical_id":
            canonical_col_id = cid
        if logical_key not in STAFF_OWNED_COLUMN_KEYS:
            columns[logical_key] = cid

    return MondayBoardMapping(
        board_id=board_id,
        canonical_id_column_id=canonical_col_id,
        groups=groups,
        columns=columns,
    )
