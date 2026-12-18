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
from kass_publisher.conversation_publisher import ConversationPublisher
from kass_publisher.destinations.monday.config import (
    DEFAULT_CONTENT_WORKSPACE_ID,
    STAFF_OWNED_COLUMN_KEYS,
)
from kass_publisher.destinations.monday.provision import ensure_content_workspace
from kass_publisher.destinations.monday.write_client import MondayWriteClient
from kass_publisher.postgres_repository import PostgresPublishingRepository


class _FakeM3MondayServer:
    """In-memory Monday GraphQL simulator supporting provisioning, items, relations, and updates."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._next_board_id = 6001
        self._next_item_id = 8001
        self._next_update_id = 9001
        self._next_col_seq = 1
        self.boards: dict[str, dict] = {}
        self.items: dict[str, dict] = {}
        self.updates: list[dict] = []

    def transport(self, url: str, headers: dict, payload: dict, timeout: float) -> dict:
        query = str(payload.get("query") or "")
        variables = payload.get("variables") or {}
        self.calls.append((query, dict(variables)))

        if "boards(workspace_ids:" in query or "boards(limit:" in query:
            ws_ids = {str(x) for x in (variables.get("workspaceIds") or [])}
            return {
                "data": {
                    "boards": [
                        self._board_view(b)
                        for b in self.boards.values()
                        if not ws_ids or str(b["workspace_id"]) in ws_ids
                    ]
                }
            }

        if "boards(ids:" in query:
            req_ids = [
                str(x)
                for x in (variables.get("boardIds") or variables.get("ids") or [])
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
                "groups": [],
                "columns": [{"id": "name", "title": "Name", "type": "name", "settings_str": "{}"}],
            }
            return {"data": {"create_board": {"id": bid}}}

        if "create_group(" in query:
            bid = str(variables["boardId"])
            title = variables["groupName"]
            gid = f"grp_{title.lower().replace(' ', '_').replace('/', '_')}"
            self.boards[bid]["groups"].append({"id": gid, "title": title})
            return {"data": {"create_group": {"id": gid, "title": title}}}

        if "create_column(" in query:
            bid = str(variables["boardId"])
            cid = f"col_{self._next_col_seq}"
            self._next_col_seq += 1
            col = {
                "id": cid,
                "title": variables["title"],
                "type": variables["columnType"],
                "settings_str": variables.get("defaults") or "{}",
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

        if "create_update(" in query:
            uid = str(self._next_update_id)
            self._next_update_id += 1
            iid = str(variables["itemId"])
            self.updates.append({"id": uid, "item_id": iid, "body": variables["body"]})
            return {"data": {"create_update": {"id": uid}}}

        raise AssertionError(f"Unexpected GraphQL query: {query}")

    def _board_view(self, board: dict) -> dict:
        return {
            "id": board["id"],
            "name": board["name"],
            "groups": list(board["groups"]),
            "columns": list(board["columns"]),
        }


class _FakeM3Cursor:
    def __init__(self, db: "_FakeM3Db") -> None:
        self.db = db
        self._rows: list[dict] = []

    def __enter__(self) -> "_FakeM3Cursor":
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

        if "FROM information_schema.columns" in norm:
            self._rows = [{"ok": 1}]
            return

        if norm.startswith("CREATE ") or norm.startswith("ALTER ") or norm.startswith("DO "):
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

        if "FROM canonical.conversations c" in norm:
            project_id = params[0]
            conv_type = params[1]
            allowed = set(params[2]) if len(params) > 2 and isinstance(params[2], list) else None
            single_id = params[2] if len(params) > 2 and isinstance(params[2], str) else None
            rows = [
                dict(r)
                for r in self.db.conv_rows
                if r["project_id"] == project_id
                and r.get("conversation_type", "direct_message") == conv_type
                and (single_id is None or r["id"] == single_id)
                and (allowed is None or r["id"] in allowed)
            ]
            if " LIMIT " in norm:
                lim = int(norm.rsplit(" LIMIT ", 1)[1].split()[0])
                rows = rows[:lim]
            self._rows = rows
            return

        if "FROM canonical.conversation_participants cp" in norm:
            conv_ids, project_id = params
            self._rows = [
                dict(r)
                for r in self.db.participant_rows
                if r["project_id"] == project_id and r["conversation_id"] in conv_ids
            ]
            return

        if "FROM enrichment.reply_suggestions" in norm:
            conv_ids, project_id = params
            self._rows = [
                dict(r)
                for r in self.db.draft_rows
                if r["project_id"] == project_id and r["conversation_id"] in conv_ids
            ]
            return

        if "FROM canonical.messages m" in norm:
            conv_ids, project_id = params
            self._rows = [
                dict(r)
                for r in self.db.message_rows
                if r["project_id"] == project_id and r["conversation_id"] in conv_ids
            ]
            return

        if "FROM canonical.mentions mn" in norm:
            self._rows = []
            return

        raise AssertionError(f"Unexpected SQL in M3 test fake: {norm}")

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeM3Conn:
    def __init__(self, db: "_FakeM3Db") -> None:
        self.db = db

    def __enter__(self) -> "_FakeM3Conn":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def cursor(self) -> _FakeM3Cursor:
        return _FakeM3Cursor(self.db)

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        return None


class _FakeM3Db:
    def __init__(self) -> None:
        self.executed_sql: list[str] = []
        self.references: dict[tuple[str, str, str], dict] = {}
        self.attempts: list[list] = []
        self.runs: list[list] = []
        self.people_rows: list[dict] = []
        self.org_rows: list[dict] = []
        self.conv_rows: list[dict] = []
        self.participant_rows: list[dict] = []
        self.draft_rows: list[dict] = []
        self.message_rows: list[dict] = []


class TestMondayM3Conversations(unittest.TestCase):
    def _seed_db(self) -> _FakeM3Db:
        db = _FakeM3Db()
        t1 = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 12, 11, 16, 30, tzinfo=timezone.utc)
        due = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)

        db.people_rows = [
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "person-zack",
                "name": "Zack Kass",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/zackkass",
                "primary_handle": "zackkass",
                "is_primary_owner": True,
            },
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "person-jane",
                "name": "Jane Doe",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/janedoe",
                "primary_handle": "janedoe",
                "is_primary_owner": False,
            },
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "person-spammer",
                "name": "Lead Gen Bot",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/leadbot",
                "primary_handle": "leadbot",
                "is_primary_owner": False,
            },
        ]

        db.conv_rows = [
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "conv-reply",
                "subject": "Jane Doe",
                "source_url": None,
                "thread_external_id": "2-amFuZQ==",
                "revision": 1,
                "updated_at": t2,
                "is_spam": False,
                "spam_reason": None,
                "action_owner": "owner",
                "action_status": "awaiting_our_reply",
                "action_summary": "Send keynote fee range for March event.",
                "action_due_at": due,
                "initial_contact": t1,
                "latest_activity": t2,
                "message_count": 2,
                "intent_ids": ["speaking_request.keynote", "other_review.custom"],
                "other_intent_details": "Requested custom hybrid panel Q&A format.",
                "event_names": ["AI Summit 2027"],
            },
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "conv-spam",
                "subject": "Lead Gen Bot",
                "source_url": "https://www.linkedin.com/messaging/thread/spam-1",
                "thread_external_id": None,
                "revision": 1,
                "updated_at": t1,
                "is_spam": True,
                "spam_reason": "Unsolicited cold SaaS pitch",
                "action_owner": "none",
                "action_status": "no_action",
                "action_summary": None,
                "action_due_at": None,
                "initial_contact": t1,
                "latest_activity": t1,
                "message_count": 1,
                "intent_ids": ["sales_pitch.saas"],
                "other_intent_details": None,
                "event_names": [],
            },
            {
                "project_id": "Other_Project",
                "id": "conv-leak",
                "subject": "Wrong Account Thread",
                "source_url": "https://www.linkedin.com/messaging/thread/leak",
                "thread_external_id": None,
                "revision": 1,
                "updated_at": t1,
                "is_spam": False,
                "action_owner": "owner",
                "action_status": "awaiting_our_reply",
                "intent_ids": [],
                "event_names": [],
            },
        ]

        # Include primary owner on conv-reply; publisher should exclude owner from Participants relation
        db.participant_rows = [
            {
                "project_id": "ZackKass_LinkedIn",
                "conversation_id": "conv-reply",
                "identity_id": "id-zack",
                "person_id": "person-zack",
                "identity_type": "person",
                "is_owner": True,
            },
            {
                "project_id": "ZackKass_LinkedIn",
                "conversation_id": "conv-reply",
                "identity_id": "id-jane",
                "person_id": "person-jane",
                "identity_type": "person",
                "is_owner": False,
            },
            {
                "project_id": "ZackKass_LinkedIn",
                "conversation_id": "conv-spam",
                "identity_id": "id-spam",
                "person_id": "person-spammer",
                "identity_type": "person",
                "is_owner": False,
            },
        ]
        db.draft_rows = [
            {
                "project_id": "ZackKass_LinkedIn",
                "conversation_id": "conv-reply",
                "draft_text": "Hi Jane, thanks for reaching out! Looping in my team.",
            }
        ]
        db.message_rows = [
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "msg-1",
                "conversation_id": "conv-reply",
                "type": "direct_message",
                "content": "Hi Zack, would you keynote AI Summit?",
                "created_at": t1,
                "relative_timestamp": None,
                "author_name": "Jane Doe",
            },
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "msg-2",
                "conversation_id": "conv-reply",
                "type": "direct_message",
                "content": "Sounds great, let me know your fee schedule.",
                "created_at": t2,
                "relative_timestamp": None,
                "author_name": "Jane Doe",
            },
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "msg-3",
                "conversation_id": "conv-spam",
                "type": "direct_message",
                "content": "Buy 10x AI leads today!",
                "created_at": t1,
                "relative_timestamp": None,
                "author_name": "Lead Gen Bot",
            },
        ]
        return db

    def _make_repo(self, db: _FakeM3Db) -> PostgresPublishingRepository:
        return PostgresPublishingRepository(
            "postgresql://fake",
            project_id="ZackKass_LinkedIn",
            connect_fn=lambda _dsn: _FakeM3Conn(db),
        )

    def test_m3_conversation_publisher_syncs_relations_updates_and_preserves_staff(self) -> None:
        server = _FakeM3MondayServer()
        client = MondayWriteClient(api_token="tok-test", transport_fn=server.transport)
        cfg = ensure_content_workspace(
            client,
            workspace_id=DEFAULT_CONTENT_WORKSPACE_ID,
            project_id="ZackKass_LinkedIn",
        )
        db = self._seed_db()
        repo = self._make_repo(db)

        publisher = ConversationPublisher(
            repo=repo,
            client=client,
            conversations_mapping=cfg.conversations,
            people_mapping=cfg.people,
            destination_connection_id=cfg.destination_connection_id,
        )

        res1 = publisher.sync(limit=0)
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["scanned"], 2)
        self.assertEqual(res1["created"], 2)
        self.assertEqual(res1["skipped"], 0)
        self.assertEqual(res1["updatesCreated"], 3)
        self.assertEqual(res1["updatesSkipped"], 0)
        self.assertEqual(res1["updatesFailed"], 0)

        # Missing participants (Jane Doe, Lead Gen Bot) were auto-published to People board BEFORE DMs!
        people_items = {
            it["name"]: it
            for it in server.items.values()
            if it["board_id"] == cfg.people.board_id
        }
        self.assertIn("Jane Doe", people_items)
        self.assertIn("Lead Gen Bot", people_items)
        # Owner was excluded from Participants relation so Zack wasn't needed
        self.assertNotIn("Zack Kass", people_items)

        conv_items = {
            it["name"]: it
            for it in server.items.values()
            if it["board_id"] == cfg.conversations.board_id
        }
        self.assertEqual(set(conv_items.keys()), {"Jane Doe", "Lead Gen Bot"})

        jane_conv = conv_items["Jane Doe"]
        spam_conv = conv_items["Lead Gen Bot"]

        # Group placement
        self.assertEqual(jane_conv["group_id"], cfg.conversations.groups["Needs Our Reply"])
        self.assertEqual(spam_conv["group_id"], cfg.conversations.groups["Spam / Unsolicited"])

        # Verify Participants board_relation points to Jane Doe's Monday item ID (excluding Zack)
        part_col = cfg.conversations.columns["participants"]
        self.assertEqual(
            jane_conv["columns"][part_col],
            {"item_ids": [int(people_items["Jane Doe"]["id"])]},
        )

        # Verify Monday column formats: date, long_text, status labels, dropdown, link fallback
        cols = jane_conv["columns"]
        self.assertEqual(cols[cfg.conversations.columns["initial_contact"]], {"date": "2026-12-10"})
        self.assertEqual(cols[cfg.conversations.columns["latest_activity"]], {"date": "2026-12-11"})
        self.assertEqual(cols[cfg.conversations.columns["action_due"]], {"date": "2026-12-15"})
        self.assertEqual(cols[cfg.conversations.columns["action_owner"]], {"label": "Owner"})
        self.assertEqual(
            cols[cfg.conversations.columns["action_status"]],
            {"label": "Awaiting Our Reply"},
        )
        self.assertEqual(
            cols[cfg.conversations.columns["other_intent_details"]],
            {"text": "Requested custom hybrid panel Q&A format."},
        )
        self.assertEqual(
            cols[cfg.conversations.columns["draft_reply"]],
            {"text": "Hi Jane, thanks for reaching out! Looping in my team."},
        )
        self.assertEqual(
            cols[cfg.conversations.columns["intents"]],
            {"labels": ["other_review.custom", "speaking_request.keynote"]},
        )
        self.assertEqual(
            cols[cfg.conversations.columns["thread_link"]],
            {"url": "https://www.linkedin.com/messaging/thread/2-amFuZQ==/", "text": "Jane Doe"},
        )
        self.assertEqual(
            spam_conv["columns"][cfg.conversations.columns["is_spam"]],
            {"checked": "true"},
        )

        # Chronological Monday Updates created under Jane Doe's Conversation item
        jane_updates = [u for u in server.updates if u["item_id"] == jane_conv["id"]]
        self.assertEqual(len(jane_updates), 2)
        self.assertIn("[2026-12-10 14:00 UTC] Jane Doe:", jane_updates[0]["body"])
        self.assertIn("keynote AI Summit", jane_updates[0]["body"])
        self.assertIn("[2026-12-11 16:30 UTC] Jane Doe:", jane_updates[1]["body"])

        # Simulate staff populating staff-owned columns directly in Monday UI
        staff_col_ids = {
            c["title"]: c["id"]
            for c in server.boards[cfg.conversations.board_id]["columns"]
            if c["title"] in ("Assigned Staff", "Staff Status", "Staff Notes")
        }
        for key in STAFF_OWNED_COLUMN_KEYS:
            self.assertNotIn(key, cfg.conversations.columns)
        jane_conv["columns"][staff_col_ids["Staff Notes"]] = {"text": "Important VIP note"}
        jane_conv["columns"][staff_col_ids["Staff Status"]] = {"label": "In Review"}

        # Idempotent re-sync skips all Conversations AND skips all MessageUpdates
        res2 = publisher.sync(limit=0)
        self.assertEqual(res2["scanned"], 2)
        self.assertEqual(res2["skipped"], 2)
        self.assertEqual(res2["created"], 0)
        self.assertEqual(res2["updated"], 0)
        self.assertEqual(res2["updatesCreated"], 0)
        self.assertEqual(res2["updatesSkipped"], 3)

        # Add a 3rd reply in DB + update action_status -> Scheduled, re-sync with --force too:
        # Staff notes MUST stay preserved, and old messages MUST NOT be duplicated!
        t3 = datetime(2026, 12, 12, 9, 15, tzinfo=timezone.utc)
        db.conv_rows[0]["action_status"] = "scheduled"
        db.conv_rows[0]["action_summary"] = "Call booked for Jan 10."
        db.conv_rows[0]["latest_activity"] = t3
        db.conv_rows[0]["message_count"] = 3
        db.message_rows.append(
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "msg-4",
                "conversation_id": "conv-reply",
                "type": "direct_message",
                "content": "Booked for Jan 10!",
                "created_at": t3,
                "relative_timestamp": None,
                "author_name": "Zack Kass",
            }
        )

        res3 = publisher.sync(limit=0, force=True)
        self.assertTrue(res3["ok"])
        self.assertEqual(res3["updated"], 2)
        self.assertEqual(res3["updatesCreated"], 1)
        self.assertEqual(res3["updatesSkipped"], 3)
        self.assertEqual(jane_conv["group_id"], cfg.conversations.groups["Scheduled"])
        self.assertEqual(
            jane_conv["columns"][cfg.conversations.columns["action_status"]],
            {"label": "Scheduled"},
        )
        # Staff edits preserved 100%
        self.assertEqual(jane_conv["columns"][staff_col_ids["Staff Notes"]], {"text": "Important VIP note"})
        self.assertEqual(jane_conv["columns"][staff_col_ids["Staff Status"]], {"label": "In Review"})
        # Total updates for Jane's item == 3 (msg-1, msg-2, msg-4; zero duplicates)
        self.assertEqual(len([u for u in server.updates if u["item_id"] == jane_conv["id"]]), 3)

    def test_m3_cli_stage_conversations_end_to_end(self) -> None:
        server = _FakeM3MondayServer()
        client = MondayWriteClient(api_token="tok-test", transport_fn=server.transport)
        cfg = ensure_content_workspace(
            client,
            workspace_id=DEFAULT_CONTENT_WORKSPACE_ID,
            project_id="ZackKass_LinkedIn",
        )
        db = self._seed_db()
        repo = self._make_repo(db)

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "monday-boards.json"
            cfg.save_to_file(cfg_path)
            stdout = io.StringIO()
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "MONDAY_PUBLISH_PROJECT_ID": "ZackKass_LinkedIn",
                        "MONDAY_API_TOKEN": "tok-test",
                        "MONDAY_PEOPLE_BOARD_ID": "",
                        "MONDAY_CONVERSATIONS_BOARD_ID": "",
                        "MONDAY_CONFIG_FILE": "",
                    },
                    clear=False,
                ),
                mock.patch("kass_publisher.cli.load_repo_env"),
                mock.patch("kass_publisher.cli.MondayWriteClient", return_value=client),
                mock.patch("kass_publisher.cli.PostgresPublishingRepository", return_value=repo),
                mock.patch("sys.stdout", stdout),
            ):
                rc = publisher_cli_main(
                    ["--config-file", str(cfg_path), "--stage", "conversations", "--limit", "1"]
                )
            self.assertEqual(rc, 0)
            out = json.loads(stdout.getvalue())
            self.assertTrue(out["ok"])
            self.assertEqual(out["stage"], "conversations")
            self.assertEqual(out["scanned"], 1)
            self.assertEqual(out["created"], 1)
            self.assertEqual(out["updatesCreated"], 2)


if __name__ == "__main__":
    unittest.main()
