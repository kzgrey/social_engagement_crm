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
from kass_publisher.destinations.monday.config import (
    DEFAULT_CONTENT_WORKSPACE_ID,
    STAFF_OWNED_COLUMN_KEYS,
)
from kass_publisher.destinations.monday.provision import ensure_content_workspace
from kass_publisher.destinations.monday.write_client import MondayWriteClient
from kass_publisher.notification_publisher import NotificationMentionPublisher
from kass_publisher.post_publisher import PostPublisher
from kass_publisher.postgres_repository import PostgresPublishingRepository
from test_monday_m3_conversations import _FakeM3MondayServer


class _FakeM4Cursor:
    def __init__(self, db: "_FakeM4Db") -> None:
        self.db = db
        self._rows: list[dict] = []

    def __enter__(self) -> "_FakeM4Cursor":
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
            self._rows = []
            return

        if "FROM canonical.messages m" in norm:
            conv_ids, project_id = params
            self._rows = [
                dict(r)
                for r in self.db.message_rows
                if r["project_id"] == project_id and r["conversation_id"] in conv_ids
            ]
            return

        if "FROM canonical.mentions AS mn" in norm:
            project_id = params[0]
            allowed = set(params[1]) if len(params) > 1 and isinstance(params[1], list) else None
            single_id = params[1] if len(params) > 1 and isinstance(params[1], str) else None
            linked_post_ids = {
                r.get("resolved_related_conv_id") or r.get("related_object_id")
                for r in self.db.notification_rows
                if r["project_id"] == project_id
            }
            self._rows = [
                dict(r)
                for r in self.db.standalone_mention_rows
                if r["project_id"] == project_id
                and r["post_id"] not in linked_post_ids
                and (single_id is None or r["id"] == single_id)
                and (allowed is None or r["id"] in allowed)
            ]
            return

        if "FROM canonical.mentions mn" in norm:
            conv_ids, project_id = params
            self._rows = [
                dict(r)
                for r in self.db.mention_rows
                if r["project_id"] == project_id and r["conversation_id"] in conv_ids
            ]
            return

        if "FROM canonical.notifications n" in norm:
            project_id = params[0]
            allowed = set(params[1]) if len(params) > 1 and isinstance(params[1], list) else None
            single_id = params[1] if len(params) > 1 and isinstance(params[1], str) else None
            rows = [
                dict(r)
                for r in self.db.notification_rows
                if r["project_id"] == project_id
                and (single_id is None or r["id"] == single_id)
                and (allowed is None or r["id"] in allowed)
            ]
            if " LIMIT " in norm and not norm.rstrip().endswith("LIMIT 1 ) AS post_author_lat ON TRUE"):
                tail = norm.rsplit("ORDER BY n.created_at DESC, n.id ASC", 1)[-1]
                if "LIMIT " in tail:
                    lim = int(tail.split("LIMIT ", 1)[1].split()[0])
                    rows = rows[:lim]
            self._rows = rows
            return

        raise AssertionError(f"Unexpected SQL in M4 test fake: {norm}")

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeM4Conn:
    def __init__(self, db: "_FakeM4Db") -> None:
        self.db = db

    def __enter__(self) -> "_FakeM4Conn":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def cursor(self) -> _FakeM4Cursor:
        return _FakeM4Cursor(self.db)

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        return None


class _FakeM4Db:
    def __init__(self) -> None:
        self.executed_sql: list[str] = []
        self.references: dict[tuple[str, str, str], dict] = {}
        self.attempts: list[list] = []
        self.runs: list[list] = []
        self.people_rows: list[dict] = []
        self.org_rows: list[dict] = []
        self.conv_rows: list[dict] = []
        self.participant_rows: list[dict] = []
        self.message_rows: list[dict] = []
        self.mention_rows: list[dict] = []
        self.notification_rows: list[dict] = []
        self.standalone_mention_rows: list[dict] = []


class TestMondayM4PostsAndNotifications(unittest.TestCase):
    def _seed_db(self) -> _FakeM4Db:
        db = _FakeM4Db()
        t_post = datetime(2026, 12, 16, 15, 0, tzinfo=timezone.utc)
        t_comment = datetime(2026, 12, 16, 16, 10, tzinfo=timezone.utc)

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
                "id": "person-lucas",
                "name": "Lucas de Medeiros Henrique",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/lucas-de-medeiros-henrique",
                "primary_handle": "lucas-de-medeiros-henrique",
                "is_primary_owner": False,
            },
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "person-cristina",
                "name": "Cristina Junqueira",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/cristinajunqueira",
                "primary_handle": "cristinajunqueira",
                "is_primary_owner": False,
            },
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "person-bob",
                "name": "Bob Commenter",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/bobcommenter",
                "primary_handle": "bobcommenter",
                "is_primary_owner": False,
            },
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "person-ryan",
                "name": "Ryan Kelly",
                "identity_count": 1,
                "profile_url": "https://www.linkedin.com/in/ryankelly",
                "primary_handle": "ryankelly",
                "is_primary_owner": False,
            },
        ]

        db.conv_rows = [
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "post-lucas",
                "conversation_type": "feed_post",
                "subject": "",
                "source_url": None,
                "post_external_urn": "urn:li:ugcPost:7539075345946185728",
                "revision": 1,
                "updated_at": t_comment,
                "is_spam": False,
                "spam_reason": None,
                "action_owner": "owner",
                "action_status": "awaiting_our_reply",
                "action_summary": "Thank Lucas for Mastercard Innovation Forum shoutout.",
                "action_due_at": None,
                "initial_contact": t_post,
                "latest_activity": t_comment,
                "message_count": 2,
                "intent_ids": ["social_engagement.post_mention", "testimonial.speaking_testimonial"],
                "other_intent_details": None,
                "event_names": ["Mastercard Innovation Forum"],
            },
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "post-ryan",
                "conversation_type": "feed_post",
                "subject": "Ryan Kelly: Quiet on LinkedIn",
                "source_url": "https://www.linkedin.com/feed/update/urn:li:activity:7538981316499906560/",
                "post_external_urn": "urn:li:activity:7538981316499906560",
                "revision": 1,
                "updated_at": t_post,
                "is_spam": False,
                "spam_reason": None,
                "action_owner": "none",
                "action_status": "no_action",
                "action_summary": None,
                "action_due_at": None,
                "initial_contact": t_post,
                "latest_activity": t_post,
                "message_count": 1,
                "intent_ids": ["social_engagement.post_mention"],
                "other_intent_details": None,
                "event_names": [],
            },
        ]

        # Contributors ONLY: Lucas (post author) and Bob (commenter). Cristina and Zack did NOT comment.
        db.participant_rows = [
            {
                "project_id": "ZackKass_LinkedIn",
                "conversation_id": "post-lucas",
                "identity_id": "id-lucas",
                "person_id": "person-lucas",
                "identity_type": "person",
                "is_owner": False,
            },
            {
                "project_id": "ZackKass_LinkedIn",
                "conversation_id": "post-lucas",
                "identity_id": "id-bob",
                "person_id": "person-bob",
                "identity_type": "person",
                "is_owner": False,
            },
            {
                "project_id": "ZackKass_LinkedIn",
                "conversation_id": "post-ryan",
                "identity_id": "id-ryan",
                "person_id": "person-ryan",
                "identity_type": "person",
                "is_owner": False,
            },
        ]

        db.message_rows = [
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "msg-lucas-post",
                "conversation_id": "post-lucas",
                "type": "feed_post",
                "content": "72% dos brasileiros topam ter um agente de IA... Cristina Junqueira & Zack Kass",
                "created_at": t_post,
                "relative_timestamp": None,
                "author_name": "Lucas de Medeiros Henrique",
                "author_identity_id": "id-lucas",
                "author_person_id": "person-lucas",
            },
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "msg-bob-comment",
                "conversation_id": "post-lucas",
                "type": "comment",
                "content": "Great summary from Miami!",
                "created_at": t_comment,
                "relative_timestamp": None,
                "author_name": "Bob Commenter",
                "author_identity_id": "id-bob",
                "author_person_id": "person-bob",
            },
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "msg-ryan-post",
                "conversation_id": "post-ryan",
                "type": "feed_post",
                "content": "Apparently, if you post every day on LinkedIn... thanks Zack Kass!",
                "created_at": t_post,
                "relative_timestamp": None,
                "author_name": "Ryan Kelly",
                "author_identity_id": "id-ryan",
                "author_person_id": "person-ryan",
            },
        ]

        # @Mentions: Lucas tagged Cristina Junqueira and Zack Kass; Ryan tagged Zack Kass
        db.mention_rows = [
            {
                "project_id": "ZackKass_LinkedIn",
                "conversation_id": "post-lucas",
                "mentioned_identity_id": "id-cristina",
                "mentioned_person_id": "person-cristina",
            },
            {
                "project_id": "ZackKass_LinkedIn",
                "conversation_id": "post-lucas",
                "mentioned_identity_id": "id-zack",
                "mentioned_person_id": "person-zack",
            },
            {
                "project_id": "ZackKass_LinkedIn",
                "conversation_id": "post-ryan",
                "mentioned_identity_id": "id-zack",
                "mentioned_person_id": "person-zack",
            },
        ]

        # Notification row exists ONLY for post-lucas (testing URN->Conversation resolution & unread->read),
        # while post-ryan has a standalone @mention without a canonical.notifications row!
        db.notification_rows = [
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "notif-lucas",
                "type": "mention",
                "summary": "Lucas de Medeiros Henrique mentioned you in a post.",
                "source_url": None,
                "target_url": "/feed/foryou/?highlightedUpdateUrn=urn%3Ali%3Aactivity%3A7539075345946185728",
                "related_object_type": "Conversation",
                "related_object_id": "urn:li:ugcPost:7539075345946185728",
                "resolved_related_conv_id": "post-lucas",
                "resolved_related_conv_type": "feed_post",
                "created_at": t_post,
                "read_at": None,
                "recipient_identity_id": "id-zack",
                "recipient_person_id": "person-zack",
                "actor_identity_id": "id-lucas",
                "actor_person_id": "person-lucas",
                "actor_name": "Lucas de Medeiros Henrique",
                "post_author_ref": "person-lucas",
                "is_spam": False,
                "action_status": "awaiting_our_reply",
                "intent_ids": ["social_engagement.post_mention"],
            }
        ]
        db.standalone_mention_rows = [
            {
                "project_id": "ZackKass_LinkedIn",
                "id": "mention-ryan-zack",
                "mention_text": "Zack Kass",
                "mentioned_identity_id": "id-zack",
                "mentioned_person_id": "person-zack",
                "mentioned_name": "Zack Kass",
                "message_id": "msg-ryan-post",
                "message_type": "feed_post",
                "message_content": "Apparently, if you post every day on LinkedIn... thanks Zack Kass!",
                "occurred_at": t_post,
                "author_identity_id": "id-ryan",
                "author_person_id": "person-ryan",
                "author_name": "Ryan Kelly",
                "post_id": "post-ryan",
                "post_url": "https://www.linkedin.com/feed/update/urn:li:activity:7538981316499906560/",
                "post_external_urn": "urn:li:activity:7538981316499906560",
            }
        ]
        return db

    def _make_repo(self, db: _FakeM4Db) -> PostgresPublishingRepository:
        return PostgresPublishingRepository(
            "postgresql://fake",
            project_id="ZackKass_LinkedIn",
            connect_fn=lambda _dsn: _FakeM4Conn(db),
        )

    def test_m4_post_publisher_separates_author_commenters_and_mentions(self) -> None:
        server = _FakeM3MondayServer()
        client = MondayWriteClient(api_token="tok-test", transport_fn=server.transport)
        cfg = ensure_content_workspace(
            client,
            workspace_id=DEFAULT_CONTENT_WORKSPACE_ID,
            project_id="ZackKass_LinkedIn",
        )
        db = self._seed_db()
        repo = self._make_repo(db)

        post_pub = PostPublisher(
            repo=repo,
            client=client,
            posts_mapping=cfg.posts,
            people_mapping=cfg.people,
            destination_connection_id=cfg.destination_connection_id,
        )
        res = post_pub.sync(limit=0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["scanned"], 2)
        self.assertEqual(res["created"], 2)
        self.assertEqual(res["updatesCreated"], 3)

        people_by_name = {
            it["name"]: it
            for it in server.items.values()
            if it["board_id"] == cfg.people.board_id
        }
        self.assertEqual(
            set(people_by_name.keys()),
            {
                "Lucas de Medeiros Henrique",
                "Bob Commenter",
                "Cristina Junqueira",
                "Zack Kass",
                "Ryan Kelly",
            },
        )

        posts_on_board = [
            it for it in server.items.values() if it["board_id"] == cfg.posts.board_id
        ]
        self.assertEqual(len(posts_on_board), 2)
        lucas_post = next(it for it in posts_on_board if "Lucas de Medeiros Henrique:" in it["name"])

        self.assertEqual(lucas_post["group_id"], cfg.posts.groups["Mentioned Posts"])
        p_cols = cfg.posts.columns

        # STRICT SEPARATION:
        # - Post Author = Lucas ONLY
        # - Commenters = Bob Commenter ONLY (neither Lucas nor @mentioned Cristina/Zack)
        # - Mentioned Entities = Cristina Junqueira + Zack Kass ONLY (not Bob or Lucas)
        self.assertEqual(
            lucas_post["columns"][p_cols["post_author"]],
            {"item_ids": [int(people_by_name["Lucas de Medeiros Henrique"]["id"])]},
        )
        self.assertEqual(
            lucas_post["columns"][p_cols["commenters"]],
            {"item_ids": [int(people_by_name["Bob Commenter"]["id"])]},
        )
        self.assertEqual(
            lucas_post["columns"][p_cols["mentioned_entities"]],
            {
                "item_ids": [
                    int(people_by_name["Cristina Junqueira"]["id"]),
                    int(people_by_name["Zack Kass"]["id"]),
                ]
            },
        )
        self.assertEqual(
            lucas_post["columns"][p_cols["post_url"]]["url"],
            "https://www.linkedin.com/feed/update/urn:li:ugcPost:7539075345946185728/",
        )
        self.assertEqual(lucas_post["columns"][p_cols["comments_count"]], "1")
        self.assertEqual(lucas_post["columns"][p_cols["mentions_count"]], "2")

        # Updates include full expanded post + Bob's comment
        lucas_updates = [u for u in server.updates if u["item_id"] == lucas_post["id"]]
        self.assertEqual(len(lucas_updates), 2)
        self.assertIn("72% dos brasileiros", lucas_updates[0]["body"])
        self.assertIn("Great summary from Miami!", lucas_updates[1]["body"])

    def test_m4_notification_publisher_auto_syncs_deps_and_transitions_unread_to_read(self) -> None:
        server = _FakeM3MondayServer()
        client = MondayWriteClient(api_token="tok-test", transport_fn=server.transport)
        cfg = ensure_content_workspace(
            client,
            workspace_id=DEFAULT_CONTENT_WORKSPACE_ID,
            project_id="ZackKass_LinkedIn",
        )
        db = self._seed_db()
        repo = self._make_repo(db)

        # Run NotificationMentionPublisher FIRST on a blank workspace:
        # must auto-publish missing Social Posts AND their People before wiring relations!
        notif_pub = NotificationMentionPublisher(
            repo=repo,
            client=client,
            notifications_mapping=cfg.notifications,
            people_mapping=cfg.people,
            posts_mapping=cfg.posts,
            destination_connection_id=cfg.destination_connection_id,
        )
        res1 = notif_pub.sync(limit=0)
        self.assertTrue(res1["ok"])
        # 1 Notification (notif-lucas) + 1 standalone Mention (mention-ryan-zack)
        self.assertEqual(res1["scanned"], 2)
        self.assertEqual(res1["created"], 2)

        people_by_name = {
            it["name"]: it
            for it in server.items.values()
            if it["board_id"] == cfg.people.board_id
        }
        posts_by_cid = {
            it["columns"][cfg.posts.canonical_id_column_id]: it
            for it in server.items.values()
            if it["board_id"] == cfg.posts.board_id
        }
        self.assertIn("post-lucas", posts_by_cid)
        self.assertIn("post-ryan", posts_by_cid)

        notif_items = {
            it["columns"][cfg.notifications.canonical_id_column_id]: it
            for it in server.items.values()
            if it["board_id"] == cfg.notifications.board_id
        }
        lucas_notif = notif_items["notif-lucas"]
        ryan_mention = notif_items["mention-ryan-zack"]
        n_cols = cfg.notifications.columns

        self.assertEqual(lucas_notif["group_id"], cfg.notifications.groups["Unread Mentions"])
        self.assertEqual(lucas_notif["columns"][n_cols["read_state"]], {"label": "Unread"})
        self.assertEqual(
            lucas_notif["columns"][n_cols["actor"]],
            {"item_ids": [int(people_by_name["Lucas de Medeiros Henrique"]["id"])]},
        )
        self.assertEqual(
            lucas_notif["columns"][n_cols["mentioned_entity"]],
            {
                "item_ids": [
                    int(people_by_name["Cristina Junqueira"]["id"]),
                    int(people_by_name["Zack Kass"]["id"]),
                ]
            },
        )
        self.assertEqual(
            lucas_notif["columns"][n_cols["source_post"]],
            {"item_ids": [int(posts_by_cid["post-lucas"]["id"])]},
        )
        self.assertTrue(
            lucas_notif["columns"][n_cols["target_link"]]["url"].startswith(
                "https://www.linkedin.com/feed/foryou/"
            )
        )

        # Standalone mention row linked cleanly to Ryan Kelly + Zack Kass + Ryan's post
        self.assertEqual(ryan_mention["group_id"], cfg.notifications.groups["Read Mentions"])
        self.assertEqual(
            ryan_mention["columns"][n_cols["actor"]],
            {"item_ids": [int(people_by_name["Ryan Kelly"]["id"])]},
        )
        self.assertEqual(
            ryan_mention["columns"][n_cols["source_post"]],
            {"item_ids": [int(posts_by_cid["post-ryan"]["id"])]},
        )

        # Simulate staff triaging the notification in Monday UI, then transition Unread -> Read in DB
        staff_status_col = next(
            c["id"]
            for c in server.boards[cfg.notifications.board_id]["columns"]
            if c["title"] == "Staff Status"
        )
        for key in STAFF_OWNED_COLUMN_KEYS:
            self.assertNotIn(key, n_cols)
        lucas_notif["columns"][staff_status_col] = {"label": "Engaged"}
        db.notification_rows[0]["read_at"] = datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)

        res2 = notif_pub.sync(limit=0)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["created"], 0)
        self.assertEqual(res2["updated"], 1)
        self.assertEqual(res2["skipped"], 1)
        self.assertEqual(lucas_notif["group_id"], cfg.notifications.groups["Read Mentions"])
        self.assertEqual(lucas_notif["columns"][n_cols["read_state"]], {"label": "Read"})
        # Staff Status preserved!
        self.assertEqual(lucas_notif["columns"][staff_status_col], {"label": "Engaged"})

    def test_m4_cli_stage_all_runs_full_topological_dag_idempotently(self) -> None:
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
            env_patch = {
                "MONDAY_PUBLISH_PROJECT_ID": "ZackKass_LinkedIn",
                "MONDAY_API_TOKEN": "tok-test",
                "MONDAY_PEOPLE_BOARD_ID": "",
                "MONDAY_CONVERSATIONS_BOARD_ID": "",
                "MONDAY_POSTS_BOARD_ID": "",
                "MONDAY_NOTIFICATIONS_BOARD_ID": "",
                "MONDAY_CONFIG_FILE": "",
            }
            out1 = io.StringIO()
            with (
                mock.patch.dict(os.environ, env_patch, clear=False),
                mock.patch("kass_publisher.cli.load_repo_env"),
                mock.patch("kass_publisher.cli.MondayWriteClient", return_value=client),
                mock.patch("kass_publisher.cli.PostgresPublishingRepository", return_value=repo),
                mock.patch("sys.stdout", out1),
            ):
                rc1 = publisher_cli_main(["--config-file", str(cfg_path), "--stage", "all", "--limit", "0"])
            self.assertEqual(rc1, 0)
            summary1 = json.loads(out1.getvalue())
            self.assertTrue(summary1["ok"])
            self.assertEqual(
                list(summary1["stages"].keys()),
                ["people", "conversations", "posts", "notifications"],
            )
            self.assertEqual(summary1["stages"]["people"]["created"], 5)
            self.assertEqual(summary1["stages"]["posts"]["created"], 2)
            self.assertEqual(summary1["stages"]["notifications"]["created"], 2)

            # Second full DAG pass creates 0 and updates 0 across all 4 stages
            out2 = io.StringIO()
            with (
                mock.patch.dict(os.environ, env_patch, clear=False),
                mock.patch("kass_publisher.cli.load_repo_env"),
                mock.patch("kass_publisher.cli.MondayWriteClient", return_value=client),
                mock.patch("kass_publisher.cli.PostgresPublishingRepository", return_value=repo),
                mock.patch("sys.stdout", out2),
            ):
                rc2 = publisher_cli_main(["--config-file", str(cfg_path), "--stage", "all", "--limit", "0"])
            self.assertEqual(rc2, 0)
            summary2 = json.loads(out2.getvalue())
            for st_name, st_res in summary2["stages"].items():
                self.assertEqual(st_res["created"], 0, st_name)
                self.assertEqual(st_res["updated"], 0, st_name)

            # Dry-run on --stage notifications includes both Notification and standalone Mention
            out_dry = io.StringIO()
            with (
                mock.patch.dict(os.environ, env_patch, clear=False),
                mock.patch("kass_publisher.cli.load_repo_env"),
                mock.patch("kass_publisher.cli.PostgresPublishingRepository", return_value=repo),
                mock.patch("sys.stdout", out_dry),
            ):
                rc_dry = publisher_cli_main(["--dry-run", "--stage", "notifications", "--limit", "0"])
            self.assertEqual(rc_dry, 0)
            dry_plan = json.loads(out_dry.getvalue())
            self.assertEqual(
                [item["entityType"] for item in dry_plan["items"]],
                ["Notification", "Mention"],
            )
            self.assertEqual(dry_plan["wouldSkip"], 2)


if __name__ == "__main__":
    unittest.main()
