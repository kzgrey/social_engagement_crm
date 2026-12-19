from __future__ import annotations

from datetime import datetime, timezone
from email.message import Message
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error

from kass_canonical import PublishingReference
from kass_contracts import ChangeOperation, PublishingStatus
from kass_publisher.cli import (
    build_monday_column_values,
    main as publisher_cli_main,
    plan_dry_run,
    run_smoke_publish,
)
from kass_publisher.destinations.monday.client import MondayApiError
from kass_publisher.destinations.monday.config import (
    STAFF_OWNED_COLUMN_KEYS,
    MondayBoardMapping,
    MondayPublisherConfig,
    resolve_publish_project_id,
)
from kass_publisher.destinations.monday.write_client import MondayWriteClient
from kass_publisher.postgres_repository import PostgresPublishingRepository


class _FakeCursor:
    def __init__(self, state: "_FakeDatabase") -> None:
        self.state = state
        self._rows: list[dict] = []
        self.rowcount: int = 0

    def __enter__(self) -> "_FakeCursor":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def execute(self, sql: str, params=None) -> None:
        normalized = " ".join(sql.split())
        self.state.executed.append((normalized, params))
        self.rowcount = 0
        self._rows = self.state.handle_query(normalized, params)
        if self.state.last_rowcount is not None:
            self.rowcount = self.state.last_rowcount
            self.state.last_rowcount = None

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeConnection:
    def __init__(self, state: "_FakeDatabase") -> None:
        self.state = state
        self.committed = 0
        self.rolled_back = 0
        self.closed = False

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self.state)

    def commit(self) -> None:
        self.committed += 1

    def rollback(self) -> None:
        self.rolled_back += 1

    def close(self) -> None:
        self.closed = True


class _FakeDatabase:
    def __init__(self, *, schema_ready: bool = True) -> None:
        self.schema_ready = schema_ready
        self.executed: list[tuple[str, object]] = []
        self.last_rowcount: int | None = None
        self.references: dict[tuple[str, str, str], dict] = {}
        self.attempts: list[dict] = []
        self.runs: list[dict] = []

        self.people_rows: list[dict] = []
        self.org_rows: list[dict] = []
        self.conv_rows: list[dict] = []
        self.post_rows: list[dict] = []
        self.participant_rows: list[dict] = []
        self.draft_rows: list[dict] = []
        self.message_rows: list[dict] = []
        self.mention_rows: list[dict] = []
        self.notification_rows: list[dict] = []

    def connect(self, _dsn: str) -> _FakeConnection:
        return _FakeConnection(self)

    def handle_query(self, sql: str, params) -> list[dict]:
        if sql == "SELECT 1 AS ok":
            return [{"ok": 1}]
        if sql.startswith("SELECT to_regclass("):
            return [{"reg": params[0] if self.schema_ready else None}]
        if "FROM information_schema.columns" in sql:
            return [{"ok": 1}] if self.schema_ready else []
        if params is None:
            return []

        if sql.startswith(
            "SELECT destination_connection_id, entity_type, entity_id,"
        ):
            key = (params[0], params[1], params[2])
            row = self.references.get(key)
            return [dict(row)] if row else []

        if sql.startswith("INSERT INTO publishing.publishing_references"):
            key = (params[0], params[1], params[2])
            self.references[key] = {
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
            self.last_rowcount = 1
            return []

        if sql.startswith("DELETE FROM publishing.publishing_references"):
            key = (params[0], params[1], params[2])
            existed = key in self.references
            self.references.pop(key, None)
            self.last_rowcount = 1 if existed else 0
            return []

        if sql.startswith("INSERT INTO publishing.publish_attempts"):
            self.attempts.append(
                {
                    "attempt_id": params[0],
                    "destination_connection_id": params[1],
                    "entity_type": params[2],
                    "entity_id": params[3],
                    "published_revision": params[4],
                    "operation": params[5],
                    "status": params[6],
                    "destination_external_id": params[7],
                    "failure_reason": params[8],
                    "attempted_at": params[9],
                }
            )
            return []

        if sql.startswith("INSERT INTO publishing.publish_runs"):
            self.runs.append(
                {
                    "run_id": params[0],
                    "destination_connection_id": params[1],
                    "project_id": params[2],
                    "stage": params[3],
                    "dry_run": params[4],
                    "scanned_count": params[7],
                    "created_count": params[8],
                    "updated_count": params[9],
                    "skipped_count": params[10],
                    "failed_count": params[11],
                }
            )
            return []

        if sql.startswith("SELECT DISTINCT entity_id FROM publishing.publishing_references"):
            conn_id = params[0]
            allowed_types = set(params[1]) if len(params) > 1 else None
            return [
                {"entity_id": row["entity_id"]}
                for row in self.references.values()
                if row["destination_connection_id"] == conn_id
                and (allowed_types is None or row["entity_type"] in allowed_types)
            ]

        if "FROM canonical.people p" in sql:
            project_id = params[0]
            allowed_ids = None
            entity_id = None
            if len(params) > 1:
                if isinstance(params[1], list):
                    allowed_ids = set(params[1])
                else:
                    entity_id = params[1]
            return [
                r
                for r in self.people_rows
                if r["project_id"] == project_id
                and (not entity_id or r["id"] == entity_id)
                and (allowed_ids is None or r["id"] in allowed_ids)
            ]

        if "pi.identity_type = 'organization'" in sql:
            project_id = params[0]
            allowed_ids = None
            entity_id = None
            if len(params) > 1:
                if isinstance(params[1], list):
                    allowed_ids = set(params[1])
                else:
                    entity_id = params[1]
            return [
                r
                for r in self.org_rows
                if r["project_id"] == project_id
                and (not entity_id or r["id"] == entity_id)
                and (allowed_ids is None or r["id"] in allowed_ids)
            ]

        if "FROM canonical.conversations c" in sql:
            project_id = params[0]
            conv_type = params[1]
            entity_id = params[2] if len(params) > 2 else None
            source = self.post_rows if conv_type == "feed_post" else self.conv_rows
            return [
                r
                for r in source
                if r["project_id"] == project_id and (not entity_id or r["id"] == entity_id)
            ]

        if "FROM canonical.conversation_participants cp" in sql:
            conv_ids, project_id = params
            return [
                r
                for r in self.participant_rows
                if r["project_id"] == project_id and r["conversation_id"] in conv_ids
            ]

        if "FROM enrichment.reply_suggestions" in sql:
            conv_ids, project_id = params
            return [
                r
                for r in self.draft_rows
                if r["project_id"] == project_id and r["conversation_id"] in conv_ids
            ]

        if "FROM canonical.messages m" in sql:
            conv_ids, project_id = params
            return [
                r
                for r in self.message_rows
                if r["project_id"] == project_id and r["conversation_id"] in conv_ids
            ]

        if "FROM canonical.mentions mn" in sql:
            conv_ids, project_id = params
            return [
                r
                for r in self.mention_rows
                if r["project_id"] == project_id and r["conversation_id"] in conv_ids
            ]

        if "FROM canonical.notifications n" in sql:
            project_id = params[0]
            allowed_ids = None
            entity_id = None
            if len(params) > 1:
                if isinstance(params[1], list):
                    allowed_ids = set(params[1])
                else:
                    entity_id = params[1]
            return [
                r
                for r in self.notification_rows
                if r["project_id"] == project_id
                and (not entity_id or r["id"] == entity_id)
                and (allowed_ids is None or r["id"] in allowed_ids)
            ]

        if "FROM canonical.mentions AS mn" in sql:
            project_id = params[0]
            allowed_ids = None
            entity_id = None
            if len(params) > 1:
                if isinstance(params[1], list):
                    allowed_ids = set(params[1])
                else:
                    entity_id = params[1]
            return [
                r
                for r in getattr(self, "standalone_mention_rows", [])
                if r["project_id"] == project_id
                and (not entity_id or r["id"] == entity_id)
                and (allowed_ids is None or r["id"] in allowed_ids)
            ]

        raise AssertionError(f"Unexpected SQL in test stub: {sql}")


class _FakeMondayServer:
    def __init__(self) -> None:
        self._next_id = 5000
        self.boards: dict[str, dict] = {}
        self.items: dict[str, dict] = {}
        self.updates: list[dict] = []
        self.calls: list[dict] = []
        self.scripted_responses: list = []

    def __call__(self, _url: str, _headers: dict, payload: dict, _timeout: float) -> dict:
        self.calls.append(payload)
        if self.scripted_responses:
            nxt = self.scripted_responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        query = payload.get("query") or ""
        variables = payload.get("variables") or {}

        if "items_page_by_column_values" in query:
            board_id = str(variables["boardId"])
            col_id = str(variables["columnId"])
            wanted = set(str(v) for v in variables["values"])
            matches = [
                {"id": item["id"], "name": item["name"]}
                for item in self.items.values()
                if item["board_id"] == board_id and str(item["column_values"].get(col_id, "")) in wanted
            ]
            return {"data": {"items_page_by_column_values": {"items": matches[:1]}}}

        if "items_page(limit:" in query:
            board_id = str(variables["boardIds"][0])
            matches = [
                {"id": item["id"], "name": item["name"]}
                for item in self.items.values()
                if item["board_id"] == board_id
            ]
            return {"data": {"boards": [{"items_page": {"items": matches}}]}}

        if "create_item(" in query:
            self._next_id += 1
            item_id = str(self._next_id)
            col_vals = (
                json.loads(variables["columnValues"])
                if variables.get("columnValues")
                else {}
            )
            self.items[item_id] = {
                "id": item_id,
                "board_id": str(variables["boardId"]),
                "group_id": variables.get("groupId"),
                "name": variables["itemName"],
                "column_values": col_vals,
            }
            return {"data": {"create_item": {"id": item_id}}}

        if "change_multiple_column_values(" in query:
            item_id = str(variables["itemId"])
            col_vals = json.loads(variables["columnValues"])
            # Real Monday.com ignores "name" inside change_multiple_column_values; change_simple_column_value renames.
            filtered = {k: v for k, v in col_vals.items() if k != "name"}
            self.items[item_id]["column_values"].update(filtered)
            return {"data": {"change_multiple_column_values": {"id": item_id}}}

        if "change_simple_column_value(" in query:
            item_id = str(variables["itemId"])
            if 'column_id: "name"' in query and variables.get("value"):
                self.items[item_id]["name"] = str(variables["value"])
            return {
                "data": {
                    "change_simple_column_value": {
                        "id": item_id,
                        "name": self.items[item_id]["name"],
                    }
                }
            }

        if "move_item_to_group(" in query:
            item_id = str(variables["itemId"])
            self.items[item_id]["group_id"] = variables["groupId"]
            return {"data": {"move_item_to_group": {"id": item_id}}}

        if "create_update(" in query:
            self._next_id += 1
            upd_id = str(self._next_id)
            self.updates.append(
                {"id": upd_id, "item_id": str(variables["itemId"]), "body": variables["body"]}
            )
            return {"data": {"create_update": {"id": upd_id}}}

        if "boards(workspace_ids:" in query:
            ws_id = str(variables["workspaceIds"][0])
            matches = [b for b in self.boards.values() if b["workspace_id"] == ws_id]
            return {"data": {"boards": matches}}

        if "boards(ids:" in query:
            b_id = str(variables["boardIds"][0])
            b = self.boards.get(b_id)
            return {"data": {"boards": [b] if b else []}}

        if "create_board(" in query:
            self._next_id += 1
            b_id = str(self._next_id)
            is_empty = bool(variables.get("empty"))
            self.boards[b_id] = {
                "id": b_id,
                "name": variables["boardName"],
                "workspace_id": str(variables["workspaceId"]),
                "groups": [] if is_empty else [{"id": "topics", "title": "Group Title"}],
                "columns": [{"id": "name", "title": "Name", "type": "name"}],
            }
            return {"data": {"create_board": {"id": b_id}}}

        if "create_group(" in query:
            self._next_id += 1
            g_id = f"grp_{self._next_id}"
            b = self.boards[str(variables["boardId"])]
            b["groups"].append({"id": g_id, "title": variables["groupName"]})
            return {"data": {"create_group": {"id": g_id}}}

        if "create_column(" in query:
            self._next_id += 1
            c_id = f"col_{self._next_id}"
            col = {
                "id": c_id,
                "title": variables["title"],
                "type": variables["columnType"],
            }
            self.boards[str(variables["boardId"])]["columns"].append(col)
            return {"data": {"create_column": col}}

        raise AssertionError(f"Unhandled GraphQL query: {query}")


class SingleProjectBindingTests(unittest.TestCase):
    def test_resolve_publish_project_id_enforces_single_project(self) -> None:
        with self.assertRaises(ValueError):
            resolve_publish_project_id(env={}, env_paths=[])

        for invalid in ("ALL", "all", "*", "ZackKass_LinkedIn,Kevin_LinkedIn", "A;B"):
            with self.assertRaises(ValueError):
                resolve_publish_project_id(invalid, env={}, env_paths=[])

        self.assertEqual(
            resolve_publish_project_id("ZackKass_LinkedIn", env={}, env_paths=[]),
            "ZackKass_LinkedIn",
        )
        self.assertEqual(
            resolve_publish_project_id(
                env={"MONDAY_PUBLISH_PROJECT_ID": "ZackKass_LinkedIn"},
                env_paths=[],
            ),
            "ZackKass_LinkedIn",
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            env_file = Path(tmpdir) / ".env"
            env_file.write_text('MONDAY_PUBLISH_PROJECT_ID="ZackKass_LinkedIn"\n', encoding="utf-8")
            self.assertEqual(
                resolve_publish_project_id(env={}, env_paths=[env_file]),
                "ZackKass_LinkedIn",
            )

    def test_config_and_column_builder_exclude_project_and_staff_columns(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "monday.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "people": {
                            "board_id": "1001",
                            "canonical_id_column_id": "text_cid",
                            "columns": {
                                "canonical_id": "text_cid",
                                "linkedin_profile": "link_li",
                                "staff_notes": "long_staff_notes",
                                "assigned_staff": "people_owner",
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            cfg = MondayPublisherConfig.from_env(
                project_id="ZackKass_LinkedIn",
                config_path=cfg_path,
            )
            self.assertEqual(cfg.project_id, "ZackKass_LinkedIn")
            for staff_key in STAFF_OWNED_COLUMN_KEYS:
                self.assertNotIn(staff_key, cfg.people.columns)

        mapping = MondayBoardMapping(
            board_id="1001",
            canonical_id_column_id="text_cid",
            columns={
                "canonical_id": "text_cid",
                "is_spam": "check_spam",
                "intents": "tags_intents",
                "project": "bad_proj",
                "project_id": "bad_proj_id",
                "account": "bad_acct",
                "staff_status": "bad_staff",
            },
        )
        from kass_publisher.postgres_repository import PublishEntityPayload

        payload = PublishEntityPayload(
            entity_type="Conversation",
            entity_id="conv-1",
            item_name="Jane Doe",
            group_hint="Needs Our Reply",
            fields={
                "canonical_id": "conv-1",
                "is_spam": True,
                "intents": ["speaking_request.keynote"],
                "project": "ZackKass_LinkedIn",
                "project_id": "ZackKass_LinkedIn",
                "account": "ZackKass_LinkedIn",
                "staff_status": "Owned",
            },
        )
        cols = build_monday_column_values(payload, mapping)
        self.assertEqual(
            cols,
            {
                "text_cid": "conv-1",
                "check_spam": {"checked": "true"},
                "tags_intents": {"labels": ["speaking_request.keynote"]},
            },
        )


class PostgresPublishingRepositoryTests(unittest.TestCase):
    def _seed_sample_db(self) -> _FakeDatabase:
        db = _FakeDatabase()
        now = datetime(2026, 12, 16, 18, 0, tzinfo=timezone.utc)
        db.people_rows = [
            {
                "id": "person-zack",
                "project_id": "ZackKass_LinkedIn",
                "name": "Zack Kass",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/zackkass",
                "primary_handle": "zackkass",
                "is_primary_owner": True,
            },
            {
                "id": "person-other-acct",
                "project_id": "Kevin_LinkedIn",
                "name": "Other Account Person",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/other",
                "primary_handle": "other",
                "is_primary_owner": False,
            },
        ]
        db.org_rows = [
            {
                "id": "org-1",
                "project_id": "ZackKass_LinkedIn",
                "name": "Acme Robotics",
                "profile_url": "https://www.linkedin.com/company/acme",
                "primary_handle": "acme",
            }
        ]
        db.conv_rows = [
            {
                "id": "conv-dm-1",
                "project_id": "ZackKass_LinkedIn",
                "subject": "Jane Doe",
                "source_url": "https://www.linkedin.com/messaging/thread/1",
                "revision": 1,
                "updated_at": now,
                "is_spam": False,
                "spam_reason": None,
                "action_owner": "owner",
                "action_status": "awaiting_our_reply",
                "action_summary": "Reply with speaking availability",
                "action_due_at": None,
                "initial_contact": now,
                "latest_activity": now,
                "message_count": 1,
                "intent_ids": ["speaking_request.keynote", "other_review.ambiguous"],
                "other_intent_details": "Requested custom panel hybrid format",
                "event_names": ["AI Summit 2027"],
            }
        ]
        db.post_rows = [
            {
                "id": "conv-post-1",
                "project_id": "ZackKass_LinkedIn",
                "subject": "Lucas de Medeiros Henrique",
                "source_url": "https://www.linkedin.com/feed/update/1",
                "revision": 1,
                "updated_at": now,
                "is_spam": False,
                "spam_reason": None,
                "action_owner": "none",
                "action_status": "no_action",
                "action_summary": None,
                "action_due_at": None,
                "initial_contact": now,
                "latest_activity": now,
                "message_count": 1,
                "intent_ids": ["fan_mail.inspiration"],
                "other_intent_details": None,
                "event_names": [],
            }
        ]
        db.participant_rows = [
            {
                "conversation_id": "conv-dm-1",
                "project_id": "ZackKass_LinkedIn",
                "identity_id": "pi-jane",
                "person_id": "person-jane",
                "identity_type": "person",
            },
            {
                "conversation_id": "conv-post-1",
                "project_id": "ZackKass_LinkedIn",
                "identity_id": "pi-lucas",
                "person_id": "person-lucas",
                "identity_type": "person",
            },
        ]
        db.draft_rows = [
            {
                "conversation_id": "conv-dm-1",
                "project_id": "ZackKass_LinkedIn",
                "draft_text": "Thanks Jane, looping in my team now.",
            }
        ]
        db.message_rows = [
            {
                "id": "msg-dm-1",
                "conversation_id": "conv-dm-1",
                "project_id": "ZackKass_LinkedIn",
                "type": "message",
                "content": "Can Zack keynote our summit?",
                "created_at": now,
                "relative_timestamp": "2h",
                "author_name": "Jane Doe",
                "author_identity_id": "pi-jane",
                "author_person_id": "person-jane",
            },
            {
                "id": "msg-post-1",
                "conversation_id": "conv-post-1",
                "project_id": "ZackKass_LinkedIn",
                "type": "feed_post",
                "content": "Great quote by Zack Kass!",
                "created_at": now,
                "relative_timestamp": "4h",
                "author_name": "Lucas de Medeiros Henrique",
                "author_identity_id": "pi-lucas",
                "author_person_id": "person-lucas",
            },
        ]
        db.mention_rows = [
            {
                "conversation_id": "conv-post-1",
                "project_id": "ZackKass_LinkedIn",
                "mentioned_identity_id": "pi-zack",
                "mentioned_person_id": "person-zack",
            }
        ]
        db.notification_rows = [
            {
                "id": "notif-1",
                "project_id": "ZackKass_LinkedIn",
                "type": "mention",
                "summary": "Lucas de Medeiros Henrique mentioned you in a post.",
                "target_url": "https://www.linkedin.com/feed/update/1",
                "related_object_type": "Conversation",
                "related_object_id": "conv-post-1",
                "created_at": now,
                "read_at": None,
                "actor_identity_id": "pi-lucas",
                "actor_person_id": "person-lucas",
                "actor_name": "Lucas de Medeiros Henrique",
                "is_spam": False,
                "action_status": "awaiting_our_reply",
                "intent_ids": ["mention.conference_quote"],
            }
        ]
        return db

    def test_ensure_schema_executes_migrations_only_when_missing(self) -> None:
        db_ready = _FakeDatabase(schema_ready=True)
        repo_ready = PostgresPublishingRepository(
            "postgresql://u:p@h:5432/db",
            project_id="ZackKass_LinkedIn",
            connect_fn=db_ready.connect,
        )
        repo_ready.ensure_schema()
        self.assertFalse(any("CREATE TABLE" in q for q, _ in db_ready.executed))

        db_missing = _FakeDatabase(schema_ready=False)
        repo_missing = PostgresPublishingRepository(
            "postgresql://u:p@h:5432/db",
            project_id="ZackKass_LinkedIn",
            connect_fn=db_missing.connect,
        )
        repo_missing.ensure_schema()
        self.assertTrue(any("publishing.publish_runs" in q for q, _ in db_missing.executed))
        self.assertTrue(any("payload_sha256" in q for q, _ in db_missing.executed))

    def test_snapshots_are_single_project_and_project_agnostic(self) -> None:
        db = self._seed_sample_db()
        repo = PostgresPublishingRepository(
            "postgresql://u:p@h:5432/db",
            project_id="ZackKass_LinkedIn",
            connect_fn=db.connect,
        )
        all_snaps = repo.fetch_snapshots(stage="all", limit=0)
        types = [s.entity_type for s in all_snaps]
        self.assertEqual(
            types,
            ["Person", "OrganizationIdentity", "Conversation", "FeedPost", "Notification"],
        )

        # Ensure Kevin_LinkedIn record was excluded cleanly
        self.assertNotIn("person-other-acct", {s.entity_id for s in all_snaps})

        # Ensure zero project/account fields leak into emitted payloads
        for snap in all_snaps:
            serialized = json.dumps(snap.to_dict()).lower()
            self.assertNotIn("project_id", serialized)
            self.assertNotIn('"project"', serialized)
            self.assertNotIn("kevin_linkedin", serialized)

        conv_snap = next(s for s in all_snaps if s.entity_type == "Conversation")
        self.assertEqual(conv_snap.group_hint, "Needs Our Reply")
        self.assertEqual(conv_snap.fields["other_intent_details"], "Requested custom panel hybrid format")
        self.assertEqual(conv_snap.fields["event"], "AI Summit 2027")
        self.assertEqual(conv_snap.fields["draft_reply"], "Thanks Jane, looping in my team now.")

        post_snap = next(s for s in all_snaps if s.entity_type == "FeedPost")
        self.assertEqual(post_snap.group_hint, "Mentioned Posts")
        self.assertEqual(post_snap.fields["post_author_ref"], "person-lucas")
        self.assertEqual(post_snap.fields["mentioned_entity_refs"], ["person-zack"])

        notif_snap = next(s for s in all_snaps if s.entity_type == "Notification")
        self.assertEqual(notif_snap.group_hint, "Unread Mentions")
        self.assertEqual(notif_snap.fields["read_state"], "Unread")
        self.assertEqual(notif_snap.fields["source_post_id"], "conv-post-1")


class MondayWriteClientTests(unittest.TestCase):
    def test_crud_and_lookup_operations(self) -> None:
        server = _FakeMondayServer()
        client = MondayWriteClient(
            api_token="tok-123",
            transport_fn=server,
            sleep_fn=lambda _s: None,
        )

        item_id = client.create_item(
            board_id="9001",
            item_name="Zack Kass",
            group_id="topics",
            column_values={"text_cid": "person-zack"},
        )
        self.assertEqual(
            client.find_item_by_column_value(
                board_id="9001", column_id="text_cid", value="person-zack"
            ),
            item_id,
        )
        self.assertEqual(
            client.find_item_by_name(board_id="9001", item_name="Zack Kass"),
            item_id,
        )
        self.assertEqual(
            client.change_multiple_column_values(
                board_id="9001", item_id=item_id, column_values={"text_role": "Owner"}
            ),
            item_id,
        )
        self.assertEqual(server.items[item_id]["column_values"]["text_role"], "Owner")
        self.assertEqual(client.move_item_to_group(item_id=item_id, group_id="archived"), item_id)
        self.assertEqual(server.items[item_id]["group_id"], "archived")

        upd_id = client.create_update(item_id=item_id, body="Hello update")
        self.assertEqual(server.updates[0]["id"], upd_id)

    def test_retries_on_complexity_budget_and_http_429(self) -> None:
        server = _FakeMondayServer()
        sleeps: list[float] = []
        client = MondayWriteClient(
            api_token="tok-123",
            max_retries=2,
            backoff_base_s=0.5,
            transport_fn=server,
            sleep_fn=sleeps.append,
        )

        headers = Message()
        headers["Retry-After"] = "3"
        http_429 = urllib.error.HTTPError(
            url="https://api.monday.com/v2",
            code=429,
            msg="Too Many Requests",
            hdrs=headers,
            fp=io.BytesIO(b"rate limited"),
        )
        gql_complexity = {
            "errors": [
                {
                    "message": "Complexity budget exhausted, query cost 1000, budget remaining 0, reset in 2 seconds.",
                    "extensions": {"code": "COMPLEXITY_BUDGET_EXHAUSTED"},
                }
            ]
        }
        server.scripted_responses = [
            http_429,
            gql_complexity,
            {"data": {"create_item": {"id": "7777"}}},
        ]
        created = client.create_item(board_id="9001", item_name="Retry Item")
        self.assertEqual(created, "7777")
        self.assertEqual(sleeps, [3.0, 2.0])

        # Exhausting retries surfaces MondayApiError
        server.scripted_responses = [gql_complexity, gql_complexity, gql_complexity]
        with self.assertRaises(MondayApiError):
            client.create_item(board_id="9001", item_name="Fail Item")


class PublisherReconciliationAndSmokeTests(unittest.TestCase):
    def test_dry_run_create_skip_reconcile_and_hash_update_lifecycle(self) -> None:
        db = _FakeDatabase()
        db.people_rows = [
            {
                "id": "person-zack",
                "project_id": "ZackKass_LinkedIn",
                "name": "Zack Kass",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/zackkass",
                "primary_handle": "zackkass",
                "is_primary_owner": True,
            }
        ]
        repo = PostgresPublishingRepository(
            "postgresql://u:p@h:5432/db",
            project_id="ZackKass_LinkedIn",
            connect_fn=db.connect,
        )
        server = _FakeMondayServer()
        client = MondayWriteClient(
            api_token="tok-123",
            transport_fn=server,
            sleep_fn=lambda _s: None,
        )

        # 1. Initial dry-run plans create without writes
        dry1 = plan_dry_run(
            repo=repo,
            destination_connection_id="monday-sandbox",
            stage="people",
            limit=5,
        )
        self.assertEqual((dry1["wouldCreate"], dry1["wouldUpdate"], dry1["wouldSkip"]), (1, 0, 0))
        self.assertEqual(len(server.items), 0)
        self.assertEqual(len(db.references), 0)

        # 2. First smoke publish creates Monday item + persists PublishingReference + audit records
        res1 = run_smoke_publish(
            repo=repo,
            client=client,
            board_id="9999",
            destination_connection_id="monday-sandbox",
            stage="people",
            limit=1,
            canonical_id_column_id="text_cid",
        )
        self.assertTrue(res1["ok"])
        self.assertEqual((res1["created"], res1["updated"], res1["skipped"]), (1, 0, 0))
        self.assertEqual(len(server.items), 1)
        ref1 = repo.get_reference("monday-sandbox", "Person", "person-zack")
        self.assertIsNotNone(ref1)
        monday_item_id = ref1.destination_external_id
        self.assertEqual(ref1.last_published_revision, 1)
        self.assertTrue(bool(ref1.payload_sha256))
        self.assertEqual(len(db.runs), 1)
        self.assertEqual(len(db.attempts), 1)

        # 3. Second dry-run and second smoke publish skip unchanged payload with zero Monday mutations
        dry2 = plan_dry_run(
            repo=repo,
            destination_connection_id="monday-sandbox",
            stage="people",
            limit=5,
        )
        self.assertEqual((dry2["wouldCreate"], dry2["wouldUpdate"], dry2["wouldSkip"]), (0, 0, 1))
        calls_before_skip = len(server.calls)
        res2 = run_smoke_publish(
            repo=repo,
            client=client,
            board_id="9999",
            destination_connection_id="monday-sandbox",
            stage="people",
            limit=1,
            canonical_id_column_id="text_cid",
        )
        self.assertEqual((res2["created"], res2["updated"], res2["skipped"]), (0, 0, 1))
        self.assertEqual(len(server.calls), calls_before_skip)

        # 4. Delete local PublishingReference, then re-run: reconciles via column lookup without duplicate!
        deleted = repo.delete_reference("monday-sandbox", "Person", "person-zack")
        self.assertEqual(deleted, 1)
        res3 = run_smoke_publish(
            repo=repo,
            client=client,
            board_id="9999",
            destination_connection_id="monday-sandbox",
            stage="people",
            limit=1,
            canonical_id_column_id="text_cid",
        )
        self.assertEqual(res3["results"][0]["operation"], ChangeOperation.UPDATE.value)
        self.assertEqual(len(server.items), 1)
        relinked_ref = repo.get_reference("monday-sandbox", "Person", "person-zack")
        self.assertEqual(relinked_ref.destination_external_id, monday_item_id)

        # 5. Mutate canonical record -> new payload_sha256 -> dry-run plans update(rev=2), smoke run updates
        db.people_rows[0]["identity_count"] = 2
        dry4 = plan_dry_run(
            repo=repo,
            destination_connection_id="monday-sandbox",
            stage="people",
            limit=5,
        )
        self.assertEqual((dry4["wouldCreate"], dry4["wouldUpdate"], dry4["wouldSkip"]), (0, 1, 0))
        self.assertEqual(dry4["items"][0]["targetRevision"], 2)

        res4 = run_smoke_publish(
            repo=repo,
            client=client,
            board_id="9999",
            destination_connection_id="monday-sandbox",
            stage="people",
            limit=1,
            canonical_id_column_id="text_cid",
        )
        self.assertEqual((res4["created"], res4["updated"], res4["skipped"]), (0, 1, 0))
        updated_ref = repo.get_reference("monday-sandbox", "Person", "person-zack")
        self.assertEqual(updated_ref.last_published_revision, 2)
        self.assertNotEqual(updated_ref.payload_sha256, relinked_ref.payload_sha256)

    def test_cli_main_enforces_single_project_and_runs_dry_run(self) -> None:
        with mock.patch.dict(os.environ, {"MONDAY_PUBLISH_PROJECT_ID": "ALL"}, clear=False):
            rc = publisher_cli_main(["--dry-run"])
            self.assertEqual(rc, 2)

        db = _FakeDatabase()
        db.people_rows = [
            {
                "id": "person-zack",
                "project_id": "ZackKass_LinkedIn",
                "name": "Zack Kass",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/zackkass",
                "primary_handle": "zackkass",
                "is_primary_owner": True,
            }
        ]
        with mock.patch.dict(
            os.environ, {"MONDAY_PUBLISH_PROJECT_ID": "ZackKass_LinkedIn"}, clear=False
        ):
            with mock.patch(
                "kass_publisher.cli.PostgresPublishingRepository",
                side_effect=lambda dsn, project_id=None: PostgresPublishingRepository(
                    dsn, project_id=project_id, connect_fn=db.connect
                ),
            ):
                stdout_buf = io.StringIO()
                with mock.patch("sys.stdout", stdout_buf):
                    rc = publisher_cli_main(["--dry-run", "--stage", "people", "--limit", "5"])
                self.assertEqual(rc, 0)
                parsed = json.loads(stdout_buf.getvalue())
                self.assertTrue(parsed["dryRun"])
                self.assertEqual(parsed["wouldCreate"], 1)

    def test_provision_people_board_and_publish_full_columns_and_groups(self) -> None:
        from kass_publisher.destinations.monday.provision import ensure_people_board

        db = _FakeDatabase()
        db.people_rows = [
            {
                "id": "person-zack",
                "project_id": "ZackKass_LinkedIn",
                "name": "Zack Kass",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/zackkass",
                "primary_handle": "zackkass",
                "is_primary_owner": True,
            },
            {
                "id": "person-jane",
                "project_id": "ZackKass_LinkedIn",
                "name": "Jane Doe",
                "identity_count": 2,
                "profile_url": "https://www.linkedin.com/in/janedoe",
                "primary_handle": "janedoe",
                "is_primary_owner": False,
            },
        ]
        repo = PostgresPublishingRepository(
            "postgresql://u:p@h:5432/db",
            project_id="ZackKass_LinkedIn",
            connect_fn=db.connect,
        )
        server = _FakeMondayServer()
        client = MondayWriteClient(
            api_token="tok-123",
            transport_fn=server,
            sleep_fn=lambda _s: None,
        )

        mapping1 = ensure_people_board(client, workspace_id="14549224")
        self.assertEqual(len(server.boards), 1)
        self.assertIn("Primary Owner", mapping1.groups)
        self.assertIn("External Contacts", mapping1.groups)
        self.assertIn("Organizations", mapping1.groups)
        self.assertNotIn("relationship_notes", mapping1.columns)
        self.assertTrue(bool(mapping1.canonical_id_column_id))

        # Second call reuses existing board, groups, and columns without creating duplicates
        calls_before = len(server.calls)
        mapping2 = ensure_people_board(client, workspace_id="14549224")
        self.assertEqual(mapping2.board_id, mapping1.board_id)
        self.assertEqual(len(server.boards), 1)
        self.assertEqual(len(server.calls) - calls_before, 1)

        summary = run_smoke_publish(
            repo=repo,
            client=client,
            board_id=mapping1.board_id,
            destination_connection_id="monday-sandbox",
            stage="people",
            limit=5,
            mapping=mapping1,
        )
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["created"], 2)
        items_by_name = {item["name"]: item for item in server.items.values()}
        zack_item = items_by_name["Zack Kass"]
        jane_item = items_by_name["Jane Doe"]
        self.assertEqual(zack_item["group_id"], mapping1.groups["Primary Owner"])
        self.assertEqual(jane_item["group_id"], mapping1.groups["External Contacts"])
        self.assertEqual(
            zack_item["column_values"][mapping1.columns["linkedin_profile"]],
            {"url": "https://www.linkedin.com/in/zackkass", "text": "Zack Kass"},
        )
        self.assertEqual(
            zack_item["column_values"][mapping1.columns["entity_type"]],
            {"label": "Person"},
        )
        create_board_calls = [
            c for c in server.calls if "create_board(" in (c.get("query") or "")
        ]
        self.assertTrue(create_board_calls[0]["variables"]["empty"])

    def test_same_name_people_with_canonical_column_never_collide(self) -> None:
        db = _FakeDatabase()
        db.people_rows = [
            {
                "id": "person-john-1",
                "project_id": "ZackKass_LinkedIn",
                "name": "John Smith",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/johnsmith1",
                "primary_handle": "johnsmith1",
                "is_primary_owner": False,
            },
            {
                "id": "person-john-2",
                "project_id": "ZackKass_LinkedIn",
                "name": "John Smith",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/johnsmith2",
                "primary_handle": "johnsmith2",
                "is_primary_owner": False,
            },
        ]
        repo = PostgresPublishingRepository(
            "postgresql://u:p@h:5432/db",
            project_id="ZackKass_LinkedIn",
            connect_fn=db.connect,
        )
        server = _FakeMondayServer()
        client = MondayWriteClient(
            api_token="tok-123",
            transport_fn=server,
            sleep_fn=lambda _s: None,
        )
        from kass_publisher.destinations.monday.provision import ensure_people_board

        mapping = ensure_people_board(client, workspace_id="14549224")
        summary = run_smoke_publish(
            repo=repo,
            client=client,
            board_id=mapping.board_id,
            destination_connection_id="monday-sandbox",
            stage="people",
            limit=5,
            mapping=mapping,
        )
        self.assertEqual(summary["created"], 2)
        self.assertEqual(len(server.items), 2)
        cids = {
            item["column_values"][mapping.canonical_id_column_id]
            for item in server.items.values()
        }
        self.assertEqual(cids, {"person-john-1", "person-john-2"})

    def test_provision_column_type_mismatch_and_url_and_limit_zero_guards(self) -> None:
        from kass_publisher.destinations.monday.provision import ensure_people_board
        from kass_publisher.postgres_repository import PublishEntityPayload

        mapping = MondayBoardMapping(
            board_id="1001",
            canonical_id_column_id="text_cid",
            columns={"linkedin_profile": "link_col", "primary_handle": "text_handle"},
        )
        bad_payload = PublishEntityPayload(
            entity_type="Person",
            entity_id="p-1",
            item_name="Alice",
            group_hint="External Contacts",
            fields={"linkedin_profile": "not a url", "primary_handle": "  "},
        )
        self.assertEqual(build_monday_column_values(bad_payload, mapping), {})

        norm_payload = PublishEntityPayload(
            entity_type="Person",
            entity_id="p-2",
            item_name="Bob",
            group_hint="External Contacts",
            fields={"linkedin_profile": "www.linkedin.com/in/bob"},
        )
        self.assertEqual(
            build_monday_column_values(norm_payload, mapping),
            {"link_col": {"url": "https://www.linkedin.com/in/bob", "text": "Bob"}},
        )

        # Column type mismatch raises clear MondayApiError
        server = _FakeMondayServer()
        server.boards["888"] = {
            "id": "888",
            "name": "People & Organizations",
            "workspace_id": "14549224",
            "groups": [],
            "columns": [{"id": "col_x", "title": "Entity Type", "type": "text"}],
        }
        client = MondayWriteClient(
            api_token="tok-123",
            transport_fn=server,
            sleep_fn=lambda _s: None,
        )
        with self.assertRaises(MondayApiError):
            ensure_people_board(client, workspace_id="14549224")

        # --limit 0 is preserved instead of coerced to 1
        db = _FakeDatabase()
        with mock.patch.dict(
            os.environ,
            {"MONDAY_PUBLISH_PROJECT_ID": "ZackKass_LinkedIn", "MONDAY_API_TOKEN": "tok-123"},
            clear=False,
        ):
            with mock.patch(
                "kass_publisher.cli.PostgresPublishingRepository",
                side_effect=lambda dsn, project_id=None: PostgresPublishingRepository(
                    dsn, project_id=project_id, connect_fn=db.connect
                ),
            ):
                with mock.patch(
                    "kass_publisher.cli.run_smoke_publish",
                    return_value={"ok": True},
                ) as mocked_run:
                    with mock.patch("sys.stdout", io.StringIO()):
                        rc = publisher_cli_main(
                            ["--smoke-board-id", "9999", "--stage", "people", "--limit", "0"]
                        )
                    self.assertEqual(rc, 0)
                    self.assertEqual(mocked_run.call_args.kwargs["limit"], 0)

    def test_update_overwrites_monday_item_name_column_and_supports_force(self) -> None:
        from kass_publisher.destinations.monday.provision import ensure_people_board

        db = _FakeDatabase()
        db.people_rows = [
            {
                "id": "person-eva",
                "project_id": "ZackKass_LinkedIn",
                "name": "🧚🏻‍♂️ Eva Bandelj",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/eva-bandelj",
                "primary_handle": "eva-bandelj",
                "is_primary_owner": False,
            }
        ]
        repo = PostgresPublishingRepository(
            "postgresql://u:p@h:5432/db",
            project_id="ZackKass_LinkedIn",
            connect_fn=db.connect,
        )
        server = _FakeMondayServer()
        client = MondayWriteClient(
            api_token="tok-123",
            transport_fn=server,
            sleep_fn=lambda _s: None,
        )
        mapping = ensure_people_board(client, workspace_id="14549224")

        res1 = run_smoke_publish(
            repo=repo,
            client=client,
            board_id=mapping.board_id,
            destination_connection_id="monday-sandbox",
            stage="people",
            limit=5,
            mapping=mapping,
        )
        self.assertEqual(res1["created"], 1)
        item_id = next(iter(server.items.keys()))
        self.assertEqual(server.items[item_id]["name"], "🧚🏻‍♂️ Eva Bandelj")

        # Simulate enricher normalizing canonical.people.name
        db.people_rows[0]["name"] = "Eva Bandelj"
        res2 = run_smoke_publish(
            repo=repo,
            client=client,
            board_id=mapping.board_id,
            destination_connection_id="monday-sandbox",
            stage="people",
            limit=5,
            mapping=mapping,
        )
        self.assertEqual(res2["updated"], 1)
        self.assertEqual(len(server.items), 1)
        self.assertEqual(server.items[item_id]["name"], "Eva Bandelj")
        self.assertEqual(
            server.items[item_id]["column_values"][mapping.columns["linkedin_profile"]],
            {"url": "https://www.linkedin.com/in/eva-bandelj", "text": "Eva Bandelj"},
        )

        # Force flag pushes update even when payload_sha256 already matches
        server.items[item_id]["name"] = "Manual Stale Name"
        res3 = run_smoke_publish(
            repo=repo,
            client=client,
            board_id=mapping.board_id,
            destination_connection_id="monday-sandbox",
            stage="people",
            limit=5,
            mapping=mapping,
            force=True,
        )
        self.assertEqual(res3["updated"], 1)
        self.assertEqual(server.items[item_id]["name"], "Eva Bandelj")

        # --published-only refreshes only previously published items (does not add un-published rows)
        db.people_rows.append(
            {
                "id": "person-unpublished",
                "project_id": "ZackKass_LinkedIn",
                "name": "Aaron Unsynced",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/aaron",
                "primary_handle": "aaron",
                "is_primary_owner": False,
            }
        )
        db.people_rows[0]["name"] = "Eva Bandelj Cleaned"
        res4 = run_smoke_publish(
            repo=repo,
            client=client,
            board_id=mapping.board_id,
            destination_connection_id="monday-sandbox",
            stage="people",
            limit=0,
            mapping=mapping,
            published_only=True,
        )
        self.assertEqual((res4["scanned"], res4["created"], res4["updated"]), (1, 0, 1))
        self.assertEqual(len(server.items), 1)
        self.assertEqual(server.items[item_id]["name"], "Eva Bandelj Cleaned")


if __name__ == "__main__":
    unittest.main()
