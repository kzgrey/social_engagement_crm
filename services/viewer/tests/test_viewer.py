from __future__ import annotations

import unittest
from datetime import datetime, timezone
from typing import Any

from fastapi.testclient import TestClient

from kass_viewer.app import create_app
from kass_viewer.repository import PostgresViewerRepository


class _FakeCursor:
    def __init__(self, responses: list[list[dict[str, Any]]]) -> None:
        self._responses = list(responses)
        self._current: list[dict[str, Any]] = []
        self.executed: list[tuple[str, Any]] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))
        self._current = self._responses.pop(0) if self._responses else []

    def fetchone(self) -> dict[str, Any] | None:
        return self._current[0] if self._current else None

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._current)


class _FakeConnection:
    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor
        self.closed = False

    def cursor(self) -> _FakeCursor:
        return self._cursor

    def close(self) -> None:
        self.closed = True


def _make_repo(responses: list[list[dict[str, Any]]]) -> tuple[PostgresViewerRepository, _FakeCursor]:
    cursor = _FakeCursor(responses)
    conn = _FakeConnection(cursor)
    repo = PostgresViewerRepository(
        "postgresql+psycopg://kass:kass@localhost:5432/kass_crm",
        connect_fn=lambda _dsn: conn,
    )
    return repo, cursor


class ViewerRepositoryTests(unittest.TestCase):
    def test_ping_returns_true_and_normalizes_dsn(self) -> None:
        repo, cursor = _make_repo([[{"ok": 1}]])
        self.assertEqual(repo.database_url, "postgresql://kass:kass@localhost:5432/kass_crm")
        self.assertTrue(repo.ping())
        self.assertEqual(cursor.executed[0][0], "SELECT 1 AS ok")

    def test_get_overview_returns_counts_and_schema_graph(self) -> None:
        now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
        responses = [
            [{"id": "ZackKass_LinkedIn", "name": "Zack Kass", "created_at": now}],
            [{"cnt": 1}],   # projects
            [{"cnt": 10}],  # people
            [{"cnt": 12}],  # identities
            [{"cnt": 11}],  # personIdentities
            [{"cnt": 1}],   # organizationIdentities
            [{"cnt": 1}],   # connections
            [{"cnt": 20}],  # conversations
            [{"cnt": 15}],  # directMessages
            [{"cnt": 5}],   # feedPosts
            [{"cnt": 45}],  # messages
            [{"cnt": 18}],  # mentions
            [{"cnt": 6}],   # notifications
            [{"cnt": 18}],  # conversationIntents
            [{"cnt": 4}],   # notificationIntents
            [{"cnt": 3}],   # events
            [{"cnt": 22}],  # captureFiles
            [{"cnt": 2}],   # spamFlagged
            [{"cnt": 4}],   # openOwnerActions
            [{"intent_id": "speaking_request.keynote", "name": "Keynote address", "conversation_count": 7, "notification_count": 1}],
            [{"cnt": 30}],  # canonical.conversation_participants
            [{"cnt": 181}], # enrichment.intents
            [{"cnt": 18}],  # enrichment.conversation_assessments
        ]
        repo, _ = _make_repo(responses)
        overview = repo.get_overview(project_id="ZackKass_LinkedIn")
        self.assertEqual(overview["counts"]["people"], 10)
        self.assertEqual(overview["counts"]["conversations"], 20)
        self.assertEqual(overview["counts"]["notifications"], 6)
        self.assertEqual(overview["projects"][0]["created_at"], now.isoformat())
        self.assertGreaterEqual(len(overview["schemaGraph"]["nodes"]), 15)
        self.assertGreaterEqual(len(overview["schemaGraph"]["edges"]), 16)

    def test_get_person_detail_builds_ego_graph(self) -> None:
        now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
        responses = [
            [{"id": "p1", "project_id": "ZackKass_LinkedIn", "name": "Ada Lovelace", "created_at": now}],
            [{"id": "id1", "platform_id": "linkedin", "identity_type": "person", "display_name": "Ada Lovelace", "profile_url": "https://linkedin.com/in/ada", "vanity_name": "ada"}],
            [{"id": "c1", "conversation_type": "direct_message", "subject": "Keynote", "message_count": 3, "last_message_at": now}],
            [{"id": "m1", "conversation_id": "c1", "conversation_subject": "Keynote", "conversation_type": "direct_message", "content": "Hi @Ada", "created_at": now}],
            [{"id": "n1", "type": "mention", "summary": "Mentioned you", "role": "actor", "created_at": now}],
        ]
        repo, cursor = _make_repo(responses)
        detail = repo.get_person_detail("p1")
        assert detail is not None
        self.assertEqual(detail["person"]["name"], "Ada Lovelace")
        self.assertNotIn("created_at", cursor.executed[0][0])
        self.assertNotIn("updated_at", cursor.executed[0][0])
        node_ids = {n["id"] for n in detail["graph"]["nodes"]}
        self.assertIn("person:p1", node_ids)
        self.assertIn("identity:id1", node_ids)
        self.assertIn("conv:c1", node_ids)
        self.assertIn("notif:n1", node_ids)

    def test_list_people_and_conversations_pagination_and_filters(self) -> None:
        now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
        repo, cursor = _make_repo([
            [{"cnt": 883}],
            [{"id": "p1", "project_id": "ZackKass_LinkedIn", "name": "Ada Lovelace", "identity_count": 1, "conversation_count": 2, "mention_count": 0, "notification_actor_count": 0}],
            [{"cnt": 882}],
            [{"id": "c1", "project_id": "ZackKass_LinkedIn", "subject": "Keynote", "conversation_type": "direct_message", "message_count": 4, "latest_message_at": now}],
        ])
        self.assertEqual(repo.count_people(project_id="ZackKass_LinkedIn"), 883)
        people = repo.list_people(project_id="ZackKass_LinkedIn", limit=200, offset=0)
        self.assertEqual(len(people), 1)
        self.assertNotIn("p.created_at", cursor.executed[1][0])

        self.assertEqual(repo.count_conversations(has_messages="with_messages"), 882)
        convs = repo.list_conversations(has_messages="with_messages", limit=200, offset=0)
        self.assertEqual(len(convs), 1)
        self.assertIn("EXISTS (SELECT 1 FROM canonical.messages", cursor.executed[2][0])
        self.assertIn("EXISTS (SELECT 1 FROM canonical.messages", cursor.executed[3][0])

    def test_get_conversation_detail_separates_participants_and_mentions(self) -> None:
        now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
        responses = [
            [{"id": "c1", "project_id": "ZackKass_LinkedIn", "conversation_type": "feed_post", "subject": "AI Post", "created_at": now}],
            [{"identity_id": "id_author", "person_id": "p_author", "display_name": "Ryan Kelly", "person_name": "Ryan Kelly", "is_account_owner": False}],
            [{"id": "msg1", "author_identity_id": "id_author", "author_name": "Ryan Kelly", "content": "Thanks @Zack Kass", "created_at": now}],
            [{"id": "men1", "message_id": "msg1", "mentioned_identity_id": "id_zack", "mentioned_name": "Zack Kass", "mentioned_person_id": "p_zack", "mentioned_identity_type": "person", "mention_text": "@Zack Kass"}],
            [{"id": "n1", "type": "mention", "actor_name": "Ryan Kelly", "summary": "Ryan mentioned you"}],
            [{"id": "ci1", "intent_id": "fan_mail.appreciation", "intent_name": "General appreciation", "assignment_source": "llm", "confidence": 0.92}],
            [{"conversation_id": "c1", "action_owner": "none", "action_status": "no_action", "is_spam": False, "summary": "Appreciation post"}],
            [{"id": "ev1", "event_name": "AI Summit", "normalized_name": "ai summit"}],
            [],  # reply_suggestions
            [{"external_namespace": "linkedin:post", "external_id": "urn:li:activity:1", "last_synced_at": now}],
        ]
        repo, _ = _make_repo(responses)
        detail = repo.get_conversation_detail("c1")
        assert detail is not None
        self.assertEqual(len(detail["participants"]), 1)
        self.assertEqual(len(detail["mentions"]), 1)
        edge_labels = {e["label"] for e in detail["graph"]["edges"]}
        self.assertIn("participant", edge_labels)
        self.assertIn("@mentions", edge_labels)
        self.assertIn("llm", edge_labels)
        self.assertIn("references", edge_labels)

    def test_get_notification_detail_links_conversation(self) -> None:
        now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
        responses = [
            [{"id": "n1", "project_id": "ZackKass_LinkedIn", "type": "mention", "summary": "Ryan mentioned you", "actor_identity_id": "id1", "actor_person_id": "p1", "actor_name": "Ryan", "recipient_identity_id": "id2", "recipient_name": "Zack", "related_object_type": "Conversation", "related_object_id": "c1", "created_at": now}],
            [{"id": "ni1", "intent_id": "fan_mail.appreciation", "intent_name": "General appreciation", "assignment_source": "llm", "confidence": 0.9}],
            [{"notification_id": "n1", "action_owner": "none", "action_status": "no_action"}],
            # nested get_conversation_detail("c1")
            [{"id": "c1", "project_id": "ZackKass_LinkedIn", "subject": "Ryan Post", "conversation_type": "feed_post"}],
            [],  # participants
            [],  # messages
            [{"id": "men1", "message_id": "msg1", "mentioned_identity_id": "id2", "mentioned_name": "Zack Kass", "mentioned_person_id": "p2", "mentioned_identity_type": "person", "mention_text": "@Zack Kass"}],
            [],  # notifications
            [],  # intents
            [],  # assessment
            [],  # events
            [],  # reply_suggestions
            [],  # external_refs
        ]
        repo, _ = _make_repo(responses)
        detail = repo.get_notification_detail("n1")
        assert detail is not None
        self.assertEqual(detail["linkedConversation"]["conversation"]["id"], "c1")
        node_ids = {n["id"] for n in detail["graph"]["nodes"]}
        self.assertIn("notif:n1", node_ids)
        self.assertIn("conv:c1", node_ids)
        self.assertIn("person:p2", node_ids)


class _StubRepo:
    def ping(self) -> bool:
        return True

    def get_overview(self, *, project_id: str | None = None) -> dict[str, Any]:
        return {"projects": [], "counts": {"people": 2}, "schemaGraph": {"nodes": [], "edges": []}}

    def list_people(self, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"id": "p1", "name": "Ada Lovelace"}]

    def get_person_detail(self, person_id: str) -> dict[str, Any] | None:
        if person_id == "missing":
            return None
        return {"person": {"id": person_id, "name": "Ada Lovelace"}, "graph": {"nodes": [], "edges": []}}

    def list_identities(self, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"id": "id1", "display_name": "Ada"}]

    def get_identity_detail(self, identity_id: str) -> dict[str, Any] | None:
        return None if identity_id == "missing" else {"identity": {"id": identity_id}}

    def list_conversations(self, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"id": "c1", "subject": "Hello"}]

    def get_conversation_detail(self, conversation_id: str) -> dict[str, Any] | None:
        return None if conversation_id == "missing" else {"conversation": {"id": conversation_id}, "graph": {"nodes": [], "edges": []}}

    def list_notifications(self, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"id": "n1", "type": "mention"}]

    def get_notification_detail(self, notification_id: str) -> dict[str, Any] | None:
        return None if notification_id == "missing" else {"notification": {"id": notification_id}, "graph": {"nodes": [], "edges": []}}

    def list_mentions(self, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"id": "m1", "mentioned_name": "Zack Kass"}]

    def list_events(self, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"id": "e1", "event_name": "AI Summit"}]

    def list_captures(self, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"id": "cf1", "relative_path": "a.html"}]


class ViewerAppTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(create_app(repository=_StubRepo()))  # type: ignore[arg-type]

    def test_health_and_static_assets(self) -> None:
        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json(), {"ok": True, "service": "kass-viewer"})

        index = self.client.get("/")
        self.assertEqual(index.status_code, 200)
        self.assertIn("Kass Social Engagement CRM", index.text)

        css = self.client.get("/static/styles.css")
        self.assertEqual(css.status_code, 200)
        self.assertIn("color-scheme", css.text)

        js = self.client.get("/static/app.js")
        self.assertEqual(js.status_code, 200)
        self.assertIn("renderSchemaGraph", js.text)

    def test_api_routes_and_404s(self) -> None:
        self.assertEqual(self.client.get("/api/overview").json()["counts"]["people"], 2)
        people_res = self.client.get("/api/people?limit=200&offset=0").json()
        self.assertEqual(people_res["count"], 1)
        self.assertEqual(people_res["total"], 1)
        self.assertEqual(people_res["limit"], 200)
        self.assertEqual(self.client.get("/api/people/p1").json()["person"]["id"], "p1")
        self.assertEqual(self.client.get("/api/people/missing").status_code, 404)
        self.assertEqual(self.client.get("/api/identities").json()["count"], 1)
        self.assertEqual(self.client.get("/api/identities/missing").status_code, 404)
        conv_res = self.client.get("/api/conversations?has_messages=with_messages").json()
        self.assertEqual(conv_res["count"], 1)
        self.assertEqual(conv_res["total"], 1)
        self.assertEqual(self.client.get("/api/conversations/c1").json()["conversation"]["id"], "c1")
        self.assertEqual(self.client.get("/api/conversations/missing").status_code, 404)
        self.assertEqual(self.client.get("/api/notifications").json()["count"], 1)
        self.assertEqual(self.client.get("/api/notifications/n1").json()["notification"]["id"], "n1")
        self.assertEqual(self.client.get("/api/notifications/missing").status_code, 404)
        self.assertEqual(self.client.get("/api/mentions").json()["count"], 1)
        self.assertEqual(self.client.get("/api/events").json()["count"], 1)
        self.assertEqual(self.client.get("/api/captures").json()["count"], 1)


if __name__ == "__main__":
    unittest.main()
