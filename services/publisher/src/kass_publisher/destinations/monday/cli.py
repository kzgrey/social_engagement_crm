#!/usr/bin/env python3
"""Read-only sanity-check CLI for inspecting Monday.com workspaces, boards, and schemas."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

from kass_contracts import load_repo_env
from kass_publisher.destinations.monday.client import (
    DEFAULT_MONDAY_API_VERSION,
    MondayApiError,
    MondayReadOnlyClient,
    load_env_token,
)
from kass_publisher.destinations.monday.config import (
    MondayBoardMapping,
    MondayPublisherConfig,
    resolve_config_file_path,
)
from kass_publisher.destinations.monday.provision import validate_workspace_config


def _format_overview(data: dict[str, Any]) -> str:
    lines: list[str] = []
    me = data.get("me") or {}
    acct = me.get("account") or {}
    lines.append(
        f"Authenticated as : {me.get('name', '?')} <{me.get('email', '?')}> "
        f"(id={me.get('id', '?')})"
    )
    if acct:
        lines.append(
            f"Account          : {acct.get('name', '?')} "
            f"(slug={acct.get('slug', '?')}, id={acct.get('id', '?')})"
        )

    workspaces = data.get("workspaces") or []
    lines.append(f"\nWorkspaces ({len(workspaces)}):")
    for ws in workspaces:
        desc = f" — {ws['description']}" if ws.get("description") else ""
        lines.append(
            f"  - [{ws.get('id')}] {ws.get('name')} (kind={ws.get('kind', '?')}){desc}"
        )

    boards = data.get("boards") or []
    lines.append(f"\nBoards / Data Sources ({len(boards)}):")
    for b in boards:
        ws = b.get("workspace") or {}
        ws_label = ws.get("name") or "Main Workspace"
        lines.append(
            f"  * [{b.get('id')}] {b.get('name')} "
            f"(workspace={ws_label}, kind={b.get('board_kind')}, "
            f"state={b.get('state')}, items={b.get('items_count', '?')})"
        )
        groups = b.get("groups") or []
        if groups:
            g_str = ", ".join(f"{g.get('title')} ({g.get('id')})" for g in groups)
            lines.append(f"      Groups : {g_str}")
        cols = b.get("columns") or []
        for col in cols:
            labels = col.get("labels") or []
            labels_note = f" labels={labels}" if labels else ""
            lines.append(
                f"      Col    : {col.get('id')} | {col.get('title')} "
                f"({col.get('type')}){labels_note}"
            )

    users = data.get("users")
    if isinstance(users, list):
        lines.append(f"\nUsers ({len(users)}):")
        for u in users:
            role = "admin" if u.get("is_admin") else ("guest" if u.get("is_guest") else "member")
            lines.append(
                f"  - [{u.get('id')}] {u.get('name')} <{u.get('email')}> "
                f"({role}, enabled={u.get('enabled')})"
            )

    return "\n".join(lines)


def _format_board_detail(board: dict[str, Any]) -> str:
    lines: list[str] = []
    ws = board.get("workspace") or {}
    lines.append(
        f"Board: {board.get('name')} [id={board.get('id')}] "
        f"(workspace={ws.get('name') or 'Main'}, kind={board.get('board_kind')}, "
        f"items={board.get('items_count', '?')})"
    )
    lines.append("Groups:")
    for g in board.get("groups") or []:
        lines.append(f"  - {g.get('id')}: {g.get('title')} (color={g.get('color')})")
    lines.append("Columns:")
    for col in board.get("columns") or []:
        labels = col.get("labels") or []
        labels_note = f" labels={labels}" if labels else ""
        lines.append(f"  - {col.get('id')}: {col.get('title')} [{col.get('type')}]{labels_note}")

    items_page = board.get("items_page") or {}
    items = items_page.get("items") or []
    lines.append(f"Sample Items ({len(items)}):")
    for item in items:
        grp = (item.get("group") or {}).get("title") or "?"
        lines.append(f"  * [{item.get('id')}] {item.get('name')} (group={grp})")
        for cv in item.get("column_values") or []:
            txt = (cv.get("text") or "").strip()
            if txt:
                lines.append(f"      {cv.get('id')}: {txt}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    load_repo_env()
    parser = argparse.ArgumentParser(
        description="Read-only Monday.com GraphQL inspector to sanity-check credentials and list boards/schemas."
    )
    parser.add_argument(
        "--token",
        default="",
        help="Monday.com API token (defaults to $MONDAY_API_TOKEN or repo root .env)",
    )
    parser.add_argument(
        "--api-version",
        default="",
        help=f"Monday.com API-Version header (default: {DEFAULT_MONDAY_API_VERSION})",
    )
    parser.add_argument(
        "--board-id",
        default="",
        help="Inspect a specific board ID (columns, labels, groups, and sample items)",
    )
    parser.add_argument(
        "--workspace-id",
        default="",
        help="Filter and paginate all boards inside a specific Monday workspace ID",
    )
    parser.add_argument(
        "--board-limit",
        type=int,
        default=50,
        help="Maximum boards to list per page (default: 50)",
    )
    parser.add_argument(
        "--items",
        type=int,
        default=10,
        help="Sample items to fetch when --board-id is specified (default: 10)",
    )
    parser.add_argument(
        "--users",
        action="store_true",
        help="Also list users in the Monday.com account",
    )
    parser.add_argument(
        "--validate-config",
        action="store_true",
        help="Validate Monday board/group/column mappings (from --config-file or env) against live Monday schemas",
    )
    parser.add_argument(
        "--config-file",
        default=os.environ.get("MONDAY_CONFIG_FILE", ""),
        help="Optional path to Monday mapping JSON file for --validate-config",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print raw JSON response instead of formatted text",
    )
    args = parser.parse_args(argv)

    env_file_token, env_file_ver = load_env_token()
    token = (
        args.token
        or os.environ.get("MONDAY_API_TOKEN")
        or os.environ.get("MONDAY_API_KEY")
        or env_file_token
    )
    api_version = (
        args.api_version
        or os.environ.get("MONDAY_API_VERSION")
        or env_file_ver
        or DEFAULT_MONDAY_API_VERSION
    )

    try:
        client = MondayReadOnlyClient(api_token=token, api_version=api_version)
        if args.validate_config:
            cfg_path = resolve_config_file_path(args.config_file)
            try:
                cfg = MondayPublisherConfig.from_env(config_path=cfg_path)
            except ValueError as exc:
                if cfg_path is not None and not cfg_path.is_file():
                    raise ValueError(f"MONDAY_CONFIG_FILE not found: {cfg_path}") from exc
                # Allow validating board schema even when project binding isn't set during read-only inspection
                raw_json: dict[str, Any] = {}
                if cfg_path and cfg_path.is_file():
                    raw_json = json.loads(cfg_path.read_text(encoding="utf-8"))
                def _raw_map(section: str, prefix: str) -> MondayBoardMapping:
                    sec = raw_json.get(section) or {}
                    return MondayBoardMapping(
                        board_id=os.environ.get(f"{prefix}_BOARD_ID", "").strip() or str(sec.get("board_id") or ""),
                        canonical_id_column_id=os.environ.get(f"{prefix}_CANONICAL_ID_COL", "").strip() or str(sec.get("canonical_id_column_id") or ""),
                        groups=dict(sec.get("groups") or {}),
                        columns=dict(sec.get("columns") or {}),
                    )
                cfg = MondayPublisherConfig(
                    project_id="inspect-only",
                    workspace_id=args.workspace_id.strip() or str(raw_json.get("workspace_id") or ""),
                    people=_raw_map("people", "MONDAY_PEOPLE"),
                    conversations=_raw_map("conversations", "MONDAY_CONVERSATIONS"),
                    posts=_raw_map("posts", "MONDAY_POSTS"),
                    notifications=_raw_map("notifications", "MONDAY_NOTIFICATIONS"),
                )
            report = validate_workspace_config(client, cfg)
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                print(f"Config Valid: {report['ok']}")
                for board_key, b_rep in report["boards"].items():
                    print(f"  * {board_key}: status={b_rep['status']} board_id={b_rep.get('board_id') or '-'}")
                    for err in b_rep.get("errors") or []:
                        print(f"      ERROR: {err}")
                    for warn in b_rep.get("warnings") or []:
                        print(f"      WARN : {warn}")
            return 0 if report["ok"] else 1
        if args.board_id:
            result = client.inspect_board(args.board_id, item_limit=args.items)
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print(_format_board_detail(result))
        else:
            result = client.fetch_overview(
                board_limit=args.board_limit,
                include_users=args.users,
                workspace_id=args.workspace_id.strip() or None,
            )
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print(_format_overview(result))
        return 0
    except (ValueError, MondayApiError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
