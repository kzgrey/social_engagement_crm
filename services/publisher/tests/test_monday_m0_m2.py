from __future__ import annotations

from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from kass_publisher.cli import main as publisher_cli_main
from kass_publisher.destinations.monday.cli import main as monday_inspect_cli_main
from kass_publisher.destinations.monday.client import MondayReadOnlyClient
from kass_publisher.destinations.monday.config import (
    DEFAULT_CONTENT_WORKSPACE_ID,
    STAFF_OWNED_COLUMN_KEYS,
    MondayBoardMapping,
    MondayPublisherConfig,
)
from kass_publisher.destinations.monday.provision import (
    ensure_content_workspace,
    validate_workspace_config,
)
from kass_publisher.destinations.monday.write_client import MondayWriteClient
from kass_publisher.people_publisher import PeoplePublisher
from kass_publisher.postgres_repository import PostgresPublishingRepository


class _StatefulMondayServer:
    """In-memory Monday GraphQL simulator for M0 workspace inspection/provisioning & M2 sync."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._next_board_id = 5001
        self._next_item_id = 9001
        self._next_col_seq = 1
        self.boards: dict[str, dict] = {}
        self.items: dict[str, dict] = {}

    def transport(self, url: str, headers: dict, payload: dict, timeout: float) -> dict:
        query = str(payload.get("query") or "")
        variables = payload.get("variables") or {}
        self.calls.append((query, dict(variables)))

        if "workspaces(" in query:
            ws_ids = variables.get("workspaceIds") or []
            page = int(variables.get("page") or 1)
            limit = int(variables.get("boardLimit") or 50)
            matching_boards = [
                self._board_view(b)
                for b in self.boards.values()
                if not ws_ids or str(b["workspace_id"]) in {str(x) for x in ws_ids}
            ]
            start = (page - 1) * limit
            page_boards = matching_boards[start : start + limit]
            return {
                "data": {
                    "me": {
                        "id": "101",
                        "name": "Zack Bot",
                        "email": "bot@example.com",
                        "account": {"id": "77", "name": "Kass", "slug": "kass"},
                    },
                    "workspaces": [
                        {
                            "id": DEFAULT_CONTENT_WORKSPACE_ID,
                            "name": "Kass Content Workspace",
                            "kind": "open",
                            "description": "Content workspace",
                        }
                    ],
                    "boards": page_boards,
                }
            }

        if "boards(limit:" in query or "boards(workspace_ids:" in query:
            ws_ids = {str(x) for x in (variables.get("workspaceIds") or [])}
            page = int(variables.get("page") or 1)
            limit = int(variables.get("boardLimit") or variables.get("limit") or 50)
            matching_boards = [
                self._board_view(b)
                for b in self.boards.values()
                if not ws_ids or str(b["workspace_id"]) in ws_ids
            ]
            start = (page - 1) * limit
            return {"data": {"boards": matching_boards[start : start + limit]}}

        if "boards(ids:" in query:
            req_ids = [
                str(x)
                for x in (
                    variables.get("boardIds")
                    or variables.get("ids")
                    or ([variables["boardId"]] if "boardId" in variables else [])
                )
            ]
            return {
                "data": {
                    "boards": [
                        self._board_view(self.boards[bid])
                        for bid in req_ids
                        if bid in self.boards
                    ]
                }
            }

        if "create_board(" in query:
            bid = str(self._next_board_id)
            self._next_board_id += 1
            self.boards[bid] = {
                "id": bid,
                "name": variables["boardName"],
                "workspace_id": str(variables.get("workspaceId") or DEFAULT_CONTENT_WORKSPACE_ID),
                "board_kind": "public",
                "state": "active",
                "items_count": 0,
                "groups": [],
                "columns": [{"id": "name", "title": "Name", "type": "name", "settings_str": "{}"}],
            }
            return {"data": {"create_board": {"id": bid}}}

        if "create_group(" in query:
            bid = str(variables["boardId"])
            title = variables["groupName"]
            gid = f"grp_{title.lower().replace(' ', '_').replace('/', '_')}"
            self.boards[bid]["groups"].append({"id": gid, "title": title, "color": "#0086c0"})
            return {"data": {"create_group": {"id": gid, "title": title}}}

        if "create_column(" in query:
            bid = str(variables["boardId"])
            cid = f"col_{self._next_col_seq}"
            self._next_col_seq += 1
            defaults = json.loads(variables["defaults"]) if variables.get("defaults") else {}
            col = {
                "id": cid,
                "title": variables["title"],
                "type": variables["columnType"],
                "settings_str": json.dumps(defaults),
            }
            self.boards[bid]["columns"].append(col)
            return {"data": {"create_column": col}}

        if "items_page_by_column_values(" in query:
            bid = str(variables["boardId"])
            col_id = str(variables["columnId"])
            val = str((variables.get("values") or [""])[0])
            matches = [
                {"id": it["id"], "name": it["name"]}
                for it in self.items.values()
                if it["board_id"] == bid and it["columns"].get(col_id) == val
            ]
            return {"data": {"items_page_by_column_values": {"items": matches}}}

        if "create_item(" in query:
            iid = str(self._next_item_id)
            self._next_item_id += 1
            bid = str(variables["boardId"])
            col_vals = json.loads(variables.get("columnValues") or "{}")
            self.items[iid] = {
                "id": iid,
                "board_id": bid,
                "name": variables["itemName"],
                "group_id": variables.get("groupId"),
                "columns": col_vals,
            }
            self.boards[bid]["items_count"] += 1
            return {"data": {"create_item": {"id": iid, "name": variables["itemName"]}}}

        if "change_simple_column_value(" in query:
            iid = str(variables["itemId"])
            if variables.get("columnId", "name") == "name":
                self.items[iid]["name"] = variables["value"]
            return {"data": {"change_simple_column_value": {"id": iid, "name": self.items[iid]["name"]}}}

        if "change_multiple_column_values(" in query:
            iid = str(variables["itemId"])
            col_vals = json.loads(variables.get("columnValues") or "{}")
            self.items[iid]["columns"].update(col_vals)
            return {
                "data": {
                    "change_multiple_column_values": {
                        "id": iid,
                        "name": self.items[iid]["name"],
                    }
                }
            }

        if "move_item_to_group(" in query:
            iid = str(variables["itemId"])
            self.items[iid]["group_id"] = variables["groupId"]
            return {"data": {"move_item_to_group": {"id": iid}}}

        raise AssertionError(f"Unexpected GraphQL query: {query}")

    def _board_view(self, board: dict) -> dict:
        return {
            "id": board["id"],
            "name": board["name"],
            "board_kind": board["board_kind"],
            "state": board["state"],
            "items_count": board["items_count"],
            "workspace": {"id": board["workspace_id"], "name": "Kass Content Workspace"},
            "groups": list(board["groups"]),
            "columns": list(board["columns"]),
        }


class _FakePeopleCursor:
    def __init__(self, db: "_FakePeopleDb") -> None:
        self.db = db
        self._rows: list[dict] = []

    def __enter__(self) -> "_FakePeopleCursor":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def execute(self, sql: str, params=None) -> None:
        norm = " ".join(sql.split())
        self.db.executed_sql.append(norm)
        params = list(params or [])
        self._rows = []

        if norm.startswith("SELECT TO_REGCLASS(") or norm.startswith("SELECT to_regclass("):
            self._rows = [{"reg": params[0]}]
            return

        if norm.startswith("CREATE ") or norm.startswith("ALTER ") or norm.startswith("DO "):
            return

        if "FROM information_schema.columns" in norm:
            self._rows = [{"ok": 1}]
            return

        if "FROM publishing.publishing_references WHERE destination_connection_id = %s AND entity_type = %s" in norm:
            key = (params[0], params[1], params[2])
            ref = self.db.references.get(key)
            if ref:
                self._rows = [dict(ref)]
            return

        if norm.startswith("SELECT DISTINCT entity_id FROM publishing.publishing_references"):
            conn_id = params[0]
            types = set(params[1]) if len(params) > 1 else None
            self._rows = [
                {"entity_id": r["entity_id"]}
                for r in self.db.references.values()
                if r["destination_connection_id"] == conn_id
                and (types is None or r["entity_type"] in types)
            ]
            return

        if norm.startswith("INSERT INTO publishing.publishing_references"):
            key = (params[0], params[1], params[2])
            self.db.references[key] = {
                "destination_connection_id": params[0],
                "entity_type": params[1],
                "entity_id": params[2],
                "destination_object_type": params[3],
                "destination_scope": params[4],
                "destination_external_id": params[5],
                "last_published_revision": params[6],
                "last_published_at": params[7],
                "payload_sha256": params[8],
            }
            return

        if norm.startswith("INSERT INTO publishing.publish_attempts"):
            self.db.attempts.append(list(params))
            return

        if norm.startswith("INSERT INTO publishing.publish_runs"):
            self.db.runs.append(list(params))
            return

        if "FROM canonical.people p" in norm:
            project_id = params[0]
            allowed = set(params[1]) if len(params) > 1 and isinstance(params[1], list) else None
            single_id = params[1] if len(params) > 1 and isinstance(params[1], str) else None
            self._rows = [
                dict(r)
                for r in self.db.people_rows
                if r["project_id"] == project_id
                and (single_id is None or r["id"] == single_id)
                and (allowed is None or r["id"] in allowed)
            ]
            return

        if "pi.identity_type = 'organization'" in norm:
            project_id = params[0]
            allowed = set(params[1]) if len(params) > 1 and isinstance(params[1], list) else None
            single_id = params[1] if len(params) > 1 and isinstance(params[1], str) else None
            self._rows = [
                dict(r)
                for r in self.db.org_rows
                if r["project_id"] == project_id
                and (single_id is None or r["id"] == single_id)
                and (allowed is None or r["id"] in allowed)
            ]
            return

        raise AssertionError(f"Unexpected SQL in test fake: {norm}")

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self, db: "_FakePeopleDb") -> None:
        self.db = db

    def __enter__(self) -> "_FakeConn":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def cursor(self) -> _FakePeopleCursor:
        return _FakePeopleCursor(self.db)

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        return None


class _FakePeopleDb:
    def __init__(self) -> None:
        self.executed_sql: list[str] = []
        self.references: dict[tuple[str, str, str], dict] = {}
        self.attempts: list[list] = []
        self.runs: list[list] = []
        self.people_rows: list[dict] = []
        self.org_rows: list[dict] = []


class TestMondayM0AndM2(unittest.TestCase):
    def _make_repo(self, db: _FakePeopleDb, project_id: str = "ZackKass_LinkedIn") -> PostgresPublishingRepository:
        return PostgresPublishingRepository(
            "postgresql://fake",
            project_id=project_id,
            connect_fn=lambda _dsn: _FakeConn(db),
        )

    def test_m0_readonly_workspace_filter_and_pagination(self) -> None:
        server = _StatefulMondayServer()
        for idx in range(1, 4):
            bid = str(100 + idx)
            server.boards[bid] = {
                "id": bid,
                "name": f"Board {idx}",
                "workspace_id": DEFAULT_CONTENT_WORKSPACE_ID,
                "board_kind": "public",
                "state": "active",
                "items_count": 0,
                "groups": [],
                "columns": [{"id": "name", "title": "Name", "type": "name", "settings_str": "{}"}],
            }
        server.boards["999"] = {
            "id": "999",
            "name": "Unrelated Workspace Board",
            "workspace_id": "88888888",
            "board_kind": "public",
            "state": "active",
            "items_count": 0,
            "groups": [],
            "columns": [],
        }

        ro_client = MondayReadOnlyClient(
            api_token="tok-test",
            transport_fn=server.transport,
        )
        overview = ro_client.fetch_overview(
            board_limit=2,
            workspace_id=DEFAULT_CONTENT_WORKSPACE_ID,
        )
        returned_ids = [b["id"] for b in overview["boards"]]
        self.assertEqual(returned_ids, ["101", "102", "103"])
        page_vars = [v for _, v in server.calls]
        self.assertEqual(page_vars[0]["workspaceIds"], [DEFAULT_CONTENT_WORKSPACE_ID])
        self.assertEqual(page_vars[0]["page"], 1)
        self.assertEqual(page_vars[1]["workspaceIds"], [DEFAULT_CONTENT_WORKSPACE_ID])
        self.assertEqual(page_vars[1]["page"], 2)

    def test_m0_provision_4_boards_with_relations_export_and_validate(self) -> None:
        server = _StatefulMondayServer()
        client = MondayWriteClient(
            api_token="tok-test",
            transport_fn=server.transport,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "monday-boards.json"
            cfg = ensure_content_workspace(
                client,
                workspace_id=DEFAULT_CONTENT_WORKSPACE_ID,
                project_id="ZackKass_LinkedIn",
                output_config_path=cfg_path,
            )

            self.assertEqual(cfg.workspace_id, DEFAULT_CONTENT_WORKSPACE_ID)
            self.assertTrue(cfg.people.board_id)
            self.assertTrue(cfg.conversations.board_id)
            self.assertTrue(cfg.posts.board_id)
            self.assertTrue(cfg.notifications.board_id)

            # Verify saved JSON omits project_id completely and round-trips via from_env
            raw_text = cfg_path.read_text(encoding="utf-8")
            self.assertNotIn("project_id", raw_text)
            self.assertNotIn("ZackKass_LinkedIn", raw_text)

            with mock.patch.dict(os.environ, {"MONDAY_PUBLISH_PROJECT_ID": "ZackKass_LinkedIn"}, clear=False):
                reloaded = MondayPublisherConfig.from_env(config_path=cfg_path)
            self.assertEqual(reloaded.people.board_id, cfg.people.board_id)
            self.assertEqual(reloaded.notifications.columns, cfg.notifications.columns)

            # Verify cross-board board_relation defaults link to the real provisioned board IDs
            conv_participants_col = next(
                c
                for c in server.boards[cfg.conversations.board_id]["columns"]
                if c["id"] == cfg.conversations.columns["participants"]
            )
            self.assertEqual(conv_participants_col["type"], "board_relation")
            self.assertEqual(
                json.loads(conv_participants_col["settings_str"]),
                {"boardIds": [int(cfg.people.board_id)], "allowMultipleItems": True},
            )

            posts_author_col = next(
                c
                for c in server.boards[cfg.posts.board_id]["columns"]
                if c["id"] == cfg.posts.columns["post_author"]
            )
            self.assertEqual(
                json.loads(posts_author_col["settings_str"]),
                {"boardIds": [int(cfg.people.board_id)], "allowMultipleItems": False},
            )

            notif_source_post_col = next(
                c
                for c in server.boards[cfg.notifications.board_id]["columns"]
                if c["id"] == cfg.notifications.columns["source_post"]
            )
            self.assertEqual(
                json.loads(notif_source_post_col["settings_str"]),
                {"boardIds": [int(cfg.posts.board_id)], "allowMultipleItems": False},
            )

            # Validate against live server (and via inspect-monday CLI)
            report = validate_workspace_config(client, cfg)
            self.assertTrue(report["ok"])
            self.assertEqual(
                set(report["boards"].keys()),
                {"people", "conversations", "posts", "notifications"},
            )
            self.assertTrue(all(b["status"] == "valid" for b in report["boards"].values()))

            # Idempotent second provisioning call produces zero board/group/column mutations
            calls_before = len(server.calls)
            cfg2 = ensure_content_workspace(
                client,
                workspace_id=DEFAULT_CONTENT_WORKSPACE_ID,
                project_id="ZackKass_LinkedIn",
            )
            self.assertEqual(cfg2.people.board_id, cfg.people.board_id)
            new_queries = [q for q, _ in server.calls[calls_before:]]
            self.assertFalse(any("create_board(" in q for q in new_queries))
            self.assertFalse(any("create_group(" in q for q in new_queries))
            self.assertFalse(any("create_column(" in q for q in new_queries))

            # Verify inspect-monday CLI --validate-config succeeds with --config-file and via MONDAY_CONFIG_FILE
            stdout = io.StringIO()
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "MONDAY_PEOPLE_BOARD_ID": "",
                        "MONDAY_CONVERSATIONS_BOARD_ID": "",
                        "MONDAY_POSTS_BOARD_ID": "",
                        "MONDAY_NOTIFICATIONS_BOARD_ID": "",
                        "MONDAY_CONFIG_FILE": "",
                    },
                    clear=False,
                ),
                mock.patch("kass_publisher.destinations.monday.cli.load_repo_env"),
                mock.patch(
                    "kass_publisher.destinations.monday.cli.MondayReadOnlyClient",
                    return_value=MondayReadOnlyClient(
                        api_token="tok-test", transport_fn=server.transport
                    ),
                ),
                mock.patch("sys.stdout", stdout),
            ):
                rc = monday_inspect_cli_main(
                    ["--validate-config", "--config-file", str(cfg_path), "--json"]
                )
            self.assertEqual(rc, 0)
            parsed_cli = json.loads(stdout.getvalue())
            self.assertTrue(parsed_cli["ok"])

            stdout_env = io.StringIO()
            def _fake_load_repo_env() -> None:
                os.environ["MONDAY_CONFIG_FILE"] = str(cfg_path)

            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "MONDAY_PEOPLE_BOARD_ID": "",
                        "MONDAY_CONVERSATIONS_BOARD_ID": "",
                        "MONDAY_POSTS_BOARD_ID": "",
                        "MONDAY_NOTIFICATIONS_BOARD_ID": "",
                        "MONDAY_CONFIG_FILE": "",
                    },
                    clear=False,
                ),
                mock.patch(
                    "kass_publisher.destinations.monday.cli.load_repo_env",
                    side_effect=_fake_load_repo_env,
                ),
                mock.patch(
                    "kass_publisher.destinations.monday.cli.MondayReadOnlyClient",
                    return_value=MondayReadOnlyClient(
                        api_token="tok-test", transport_fn=server.transport
                    ),
                ),
                mock.patch("sys.stdout", stdout_env),
            ):
                rc_env = monday_inspect_cli_main(["--validate-config", "--json"])
            self.assertEqual(rc_env, 0)
            self.assertTrue(json.loads(stdout_env.getvalue())["ok"])

    def test_m0_validate_config_detects_missing_column(self) -> None:
        server = _StatefulMondayServer()
        client = MondayWriteClient(api_token="tok-test", transport_fn=server.transport)
        cfg = ensure_content_workspace(
            client,
            workspace_id=DEFAULT_CONTENT_WORKSPACE_ID,
            project_id="ZackKass_LinkedIn",
        )
        broken_people = MondayBoardMapping(
            board_id=cfg.people.board_id,
            canonical_id_column_id="missing_col_id",
            groups=dict(cfg.people.groups),
            columns={**cfg.people.columns, "canonical_id": "missing_col_id"},
        )
        broken_cfg = MondayPublisherConfig(
            project_id="ZackKass_LinkedIn",
            workspace_id=cfg.workspace_id,
            people=broken_people,
            conversations=cfg.conversations,
            posts=cfg.posts,
            notifications=cfg.notifications,
        )
        report = validate_workspace_config(client, broken_cfg)
        self.assertFalse(report["ok"])
        self.assertEqual(report["boards"]["people"]["status"], "invalid")

    def test_m2_people_publisher_and_lateral_snapshot_sql(self) -> None:
        server = _StatefulMondayServer()
        client = MondayWriteClient(api_token="tok-test", transport_fn=server.transport)
        cfg = ensure_content_workspace(
            client,
            workspace_id=DEFAULT_CONTENT_WORKSPACE_ID,
            project_id="ZackKass_LinkedIn",
        )

        db = _FakePeopleDb()
        db.people_rows = [
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "person-zack",
                "name": "Zack Kass",
                "identity_count": 2,
                "profile_url": "https://www.linkedin.com/in/zackkass",
                "primary_handle": "zackkass",
                "is_primary_owner": True,
            },
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "person-hari",
                "name": "Hari Nair",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/harinair",
                "primary_handle": "harinair",
                "is_primary_owner": False,
            },
            {
                "project_id": "Other_Project",
                "id": "person-kevin",
                "name": "Should Never Leak",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/kevin",
                "primary_handle": "kevin",
                "is_primary_owner": True,
            },
        ]
        db.org_rows = [
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "org-acme",
                "name": "  Acme AI Corp  ",
                "profile_url": "https://www.linkedin.com/company/acme-ai",
                "primary_handle": "acme-ai",
            }
        ]
        repo = self._make_repo(db, project_id="ZackKass_LinkedIn")

        publisher = PeoplePublisher(
            repo=repo,
            client=client,
            mapping=cfg.people,
            destination_connection_id=cfg.destination_connection_id,
        )
        res1 = publisher.sync(limit=0)
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["scanned"], 3)
        self.assertEqual(res1["created"], 3)
        self.assertEqual(res1["skipped"], 0)
        self.assertEqual(res1["failed"], 0)

        # Verify SQL uses LATERAL single-identity selection instead of mismatched MAX() columns
        people_sql = next(q for q in db.executed_sql if "FROM canonical.people p" in q)
        self.assertIn("LEFT JOIN LATERAL", people_sql)
        self.assertNotIn("MAX(pi.profile_url)", people_sql)

        # Verify project isolation & groups & no staff-owned columns overwritten
        created_names = {it["name"]: it for it in server.items.values()}
        self.assertIn("Zack Kass", created_names)
        self.assertIn("Hari Nair", created_names)
        self.assertIn("Acme AI Corp", created_names)
        self.assertNotIn("Should Never Leak", created_names)

        self.assertEqual(
            created_names["Zack Kass"]["group_id"], cfg.people.groups["Primary Owner"]
        )
        self.assertEqual(
            created_names["Hari Nair"]["group_id"], cfg.people.groups["External Contacts"]
        )
        self.assertEqual(
            created_names["Acme AI Corp"]["group_id"], cfg.people.groups["Organizations"]
        )

        # Staff-owned columns (e.g. Relationship Notes) exist on the board schema, are omitted from mapping.columns,
        # and are never written by PeoplePublisher even during forced/changed updates.
        self.assertNotIn("relationship_notes", cfg.people.columns)
        rel_col = next(
            c
            for c in server.boards[cfg.people.board_id]["columns"]
            if c["title"] == "Relationship Notes"
        )
        rel_col_id = rel_col["id"]
        self.assertTrue(
            all(rel_col_id not in it["columns"] for it in server.items.values())
        )
        for key in STAFF_OWNED_COLUMN_KEYS:
            if key in cfg.people.columns:
                self.assertNotIn(cfg.people.columns[key], created_names["Hari Nair"]["columns"])

        # Idempotent second sync skips all 3 without any item mutations
        calls_before = len(server.calls)
        res2 = publisher.sync(limit=0)
        self.assertEqual(res2["scanned"], 3)
        self.assertEqual(res2["skipped"], 3)
        self.assertEqual(res2["created"], 0)
        self.assertEqual(res2["updated"], 0)
        self.assertEqual(len(server.calls), calls_before)

        # Rename Hari Nair -> Hari K. Nair and re-sync: must update Item name via change_simple_column_value
        db.people_rows[1]["name"] = "Hari K. Nair"
        res3 = publisher.sync(limit=0)
        self.assertEqual(res3["updated"], 1)
        self.assertEqual(res3["skipped"], 2)
        hari_id = created_names["Hari Nair"]["id"]
        self.assertEqual(server.items[hari_id]["name"], "Hari K. Nair")

    def test_m2_publisher_cli_provision_workspace_and_config_file_sync(self) -> None:
        server = _StatefulMondayServer()
        client = MondayWriteClient(api_token="tok-test", transport_fn=server.transport)
        db = _FakePeopleDb()
        db.people_rows = [
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "person-1",
                "name": "Jane Doe",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/janedoe",
                "primary_handle": "janedoe",
                "is_primary_owner": False,
            }
        ]
        fake_repo = self._make_repo(db, project_id="ZackKass_LinkedIn")

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "monday-boards.json"
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "MONDAY_PUBLISH_PROJECT_ID": "ZackKass_LinkedIn",
                        "MONDAY_API_TOKEN": "tok-test",
                        "MONDAY_PEOPLE_BOARD_ID": "",
                        "MONDAY_CONVERSATIONS_BOARD_ID": "",
                        "MONDAY_POSTS_BOARD_ID": "",
                        "MONDAY_NOTIFICATIONS_BOARD_ID": "",
                        "MONDAY_CONFIG_FILE": "",
                    },
                    clear=False,
                ),
                mock.patch("kass_publisher.cli.load_repo_env"),
                mock.patch("kass_publisher.cli.MondayWriteClient", return_value=client),
                mock.patch("kass_publisher.cli.PostgresPublishingRepository", return_value=fake_repo),
            ):
                out_prov = io.StringIO()
                with mock.patch("sys.stdout", out_prov):
                    rc_prov = publisher_cli_main(
                        [
                            "--provision-workspace",
                            "--workspace-id",
                            DEFAULT_CONTENT_WORKSPACE_ID,
                            "--write-config",
                            str(cfg_path),
                        ]
                    )
                self.assertEqual(rc_prov, 0)
                prov_json = json.loads(out_prov.getvalue())
                self.assertTrue(prov_json["ok"])
                self.assertTrue(prov_json["provisionedWorkspace"])
                self.assertTrue(cfg_path.is_file())

                out_val = io.StringIO()
                with mock.patch("sys.stdout", out_val):
                    rc_val = publisher_cli_main(
                        ["--validate-config", "--config-file", str(cfg_path)]
                    )
                self.assertEqual(rc_val, 0)
                self.assertTrue(json.loads(out_val.getvalue())["ok"])

                out_sync = io.StringIO()
                with mock.patch("sys.stdout", out_sync):
                    rc_sync = publisher_cli_main(
                        ["--config-file", str(cfg_path), "--stage", "people", "--limit", "0"]
                    )
                self.assertEqual(rc_sync, 0)
                sync_json = json.loads(out_sync.getvalue())
                self.assertEqual(sync_json["created"], 1)
                self.assertEqual(sync_json["scanned"], 1)
                self.assertIn("Jane Doe", {it["name"] for it in server.items.values()})

    def test_m0_board_relation_retries_2025_10_and_gracefully_skips_if_unsupported(self) -> None:
        server = _StatefulMondayServer()
        seen_versions: list[str] = []

        def version_aware_transport(url: str, headers: dict, payload: dict, timeout: float) -> dict:
            query = str(payload.get("query") or "")
            variables = payload.get("variables") or {}
            ver = str(headers.get("API-Version") or "")
            seen_versions.append(ver)
            if "create_column(" in query and variables.get("columnType") == "board_relation":
                if ver < "2025-10":
                    return {"errors": [{"message": "This column type is not supported yet in the API"}]}
            return server.transport(url, headers, payload, timeout)

        old_ver_client = MondayWriteClient(
            api_token="tok-test",
            api_version="2024-10",
            transport_fn=version_aware_transport,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "monday-boards.json"
            cfg = ensure_content_workspace(
                old_ver_client,
                workspace_id=DEFAULT_CONTENT_WORKSPACE_ID,
                project_id="ZackKass_LinkedIn",
                output_config_path=cfg_path,
            )
            self.assertIn("2025-10", seen_versions)
            self.assertIn("participants", cfg.conversations.columns)
            self.assertIn("source_post", cfg.notifications.columns)

        # Now verify that if Monday STILL rejects board_relation even on 2025-10,
        # provisioning completes all standard columns, all 4 boards, and writes config cleanly.
        server2 = _StatefulMondayServer()

        def strict_reject_transport(url: str, headers: dict, payload: dict, timeout: float) -> dict:
            query = str(payload.get("query") or "")
            variables = payload.get("variables") or {}
            if "create_column(" in query and variables.get("columnType") == "board_relation":
                return {"errors": [{"message": "This column type is not supported yet in the API"}]}
            return server2.transport(url, headers, payload, timeout)

        strict_client = MondayWriteClient(
            api_token="tok-test",
            api_version="2025-10",
            transport_fn=strict_reject_transport,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path2 = Path(tmpdir) / "monday-boards.json"
            cfg2 = ensure_content_workspace(
                strict_client,
                workspace_id=DEFAULT_CONTENT_WORKSPACE_ID,
                project_id="ZackKass_LinkedIn",
                output_config_path=cfg_path2,
            )
            self.assertTrue(cfg_path2.is_file())
            self.assertIn("canonical_id", cfg2.conversations.columns)
            self.assertIn("intent_category", cfg2.conversations.columns)
            self.assertNotIn("participants", cfg2.conversations.columns)
            self.assertIn("canonical_id", cfg2.posts.columns)
            self.assertIn("canonical_id", cfg2.notifications.columns)


if __name__ == "__main__":
    unittest.main()
