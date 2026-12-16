from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import unittest

import httpx

from kass_canonical import Intent
from kass_contracts import AssignmentSource
from kass_enricher import (
    ConversationContext,
    ConversationMessageRecord,
    ConversationParticipantRecord,
    EnricherService,
    InMemoryEnrichmentRepository,
    OpenAIAPIError,
    OpenAIConfig,
    OpenAIConversationAnalyzer,
    PostgresEnrichmentRepository,
    SpamAssessmentResult,
    UnresolvedIdentity,
)
from kass_enricher.models import (
    CONVERSATION_ENRICHMENT_PIPELINE,
    NOTIFICATION_ENRICHMENT_PIPELINE,
    ActionAssessmentResult,
    NotificationContext,
)


class _FakeCursor:
    def __init__(self, conn: _FakeConnection) -> None:
        self._conn = conn
        self._rows: list[dict] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *args) -> None:
        return None

    def execute(self, sql: str, params=None) -> None:
        if self._conn.closed:
            raise RuntimeError("the connection is closed")
        self._conn.queries.append((sql, params))
        if "SELECT c.id" in sql:
            self._rows = list(self._conn.conv_id_rows)
        elif "FROM canonical.platform_identities pi" in sql:
            self._rows = list(self._conn.identity_rows)
        elif "FROM canonical.external_references" in sql:
            self._rows = []
        elif "FROM canonical.conversations" in sql:
            self._rows = list(self._conn.conv_detail_rows)
        elif "FROM canonical.conversation_participants" in sql:
            self._rows = []
        elif "FROM canonical.messages" in sql:
            self._rows = []
        else:
            self._rows = []

    def fetchall(self) -> list[dict]:
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _FakeConnection:
    def __init__(self) -> None:
        self.queries: list[tuple[str, object]] = []
        self.conv_id_rows: list[dict] = []
        self.identity_rows: list[dict] = []
        self.conv_detail_rows: list[dict] = []
        self.committed = False
        self.closed = False

    def cursor(self) -> _FakeCursor:
        if self.closed:
            raise RuntimeError("the connection is closed")
        return _FakeCursor(self)

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class EnricherTestCase(unittest.TestCase):
    def test_multi_intent_and_human_override_protection(self) -> None:
        repo = InMemoryEnrichmentRepository()
        repo.register_intent(Intent(id="intent-speaking", name="Speaking request"))
        repo.register_intent(Intent(id="intent-biz", name="Business opportunity"))
        service = EnricherService(repo)

        human_changes = service.record_intent_classifications(
            conversation_id="conv-1",
            input_revision=1,
            intent_ids=["intent-speaking"],
            source=AssignmentSource.HUMAN,
        )
        self.assertEqual(len(human_changes), 1)

        ai_changes = service.record_intent_classifications(
            conversation_id="conv-1",
            input_revision=2,
            intent_ids=["intent-speaking", "intent-biz"],
            source=AssignmentSource.AI,
            confidence=0.88,
            model_or_rule_version="intent-v1",
        )
        self.assertEqual(len(ai_changes), 1)
        assignments = repo.conversation_intents["conv-1"]
        self.assertEqual(len(assignments), 2)
        self.assertEqual(assignments[0].assignment_source, "human")
        self.assertEqual(assignments[1].intent_id, "intent-biz")

    def test_rejects_retired_or_unknown_intent(self) -> None:
        repo = InMemoryEnrichmentRepository()
        repo.register_intent(Intent(id="intent-retired", name="Old", enabled=False))
        service = EnricherService(repo)

        with self.assertRaises(ValueError):
            service.record_intent_classifications(
                conversation_id="conv-1",
                input_revision=1,
                intent_ids=["intent-retired"],
                source=AssignmentSource.AI,
            )

    def test_backfill_auto_detects_existing_and_updated_conversations(self) -> None:
        repo = InMemoryEnrichmentRepository(seed_default_intents=True)
        t0 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)

        repo.add_identity(
            UnresolvedIdentity(
                identity_id="id-1",
                project_id="ZackKass",
                platform_id="linkedin",
                identity_type="person",
                display_name="Elena Rostova",
                vanity_name="elena-rostova",
                profile_url="https://www.linkedin.com/in/elena-rostova/",
            )
        )
        repo.add_identity(
            UnresolvedIdentity(
                identity_id="id-org",
                project_id="ZackKass",
                platform_id="linkedin",
                identity_type="organization",
                display_name="AI Summit Corp",
            )
        )

        ctx = ConversationContext(
            conversation_id="conv-speak-1",
            project_id="ZackKass",
            platform_id="linkedin",
            subject="Keynote invitation",
            revision=1,
            updated_at=t0,
            participants=[
                ConversationParticipantRecord(
                    identity_id="id-1",
                    display_name="Elena Rostova",
                    vanity_name="elena-rostova",
                )
            ],
            messages=[
                ConversationMessageRecord(
                    id="msg-1",
                    author_identity_id="id-1",
                    author_display_name="Elena Rostova",
                    content=(
                        "Hi Zack, we would love to invite you as a keynote speaker at the "
                        "Global AI Summit this fall. Great meeting you at the conference earlier!"
                    ),
                    updated_at=t0,
                )
            ],
        )
        repo.add_conversation(ctx)

        service = EnricherService(repo)
        first = service.run_backfill_scan()
        self.assertEqual(first.identities_found, 1)
        self.assertEqual(first.identities_resolved, 1)
        self.assertEqual(first.conversations_found, 1)
        self.assertEqual(first.conversations_enriched, 1)
        self.assertEqual(len(repo.people), 1)
        self.assertIsNotNone(repo.identities["id-1"].person_id)
        self.assertIsNone(repo.identities["id-org"].person_id)

        assigned_ids = {ci.intent_id for ci in repo.conversation_intents["conv-speak-1"]}
        self.assertIn("speaking_request", assigned_ids)
        self.assertFalse(repo.conversation_assessments["conv-speak-1"].is_spam)
        self.assertEqual(len(repo.events), 1)
        self.assertEqual(next(iter(repo.events.values())).name, "Global AI Summit")
        self.assertEqual(len(repo.reply_suggestions["conv-speak-1"]), 1)

        # Second scan detects nothing new -> idempotent
        second = service.run_backfill_scan()
        self.assertEqual(second.conversations_found, 0)
        self.assertEqual(second.identities_found, 0)

        # A new message arrives later -> latest_source_updated_at advances -> auto-detected!
        t1 = t0 + timedelta(minutes=15)
        ctx.messages.append(
            ConversationMessageRecord(
                id="msg-2",
                author_identity_id="id-1",
                author_display_name="Elena Rostova",
                content="Also exploring an advisory board seat with our leadership team.",
                updated_at=t1,
            )
        )
        third = service.run_backfill_scan()
        self.assertEqual(third.conversations_found, 1)
        self.assertEqual(third.conversations_enriched, 1)
        updated_ids = {ci.intent_id for ci in repo.conversation_intents["conv-speak-1"]}
        self.assertIn("advisory_request", updated_ids)
        self.assertIn("speaking_request", updated_ids)

    def test_person_resolution_respects_project_isolation_and_display_name_rule(self) -> None:
        repo = InMemoryEnrichmentRepository(seed_default_intents=True)
        # Same display name, different profile URLs -> MUST create 2 distinct People
        repo.add_identity(
            UnresolvedIdentity(
                identity_id="id-a1",
                project_id="Kevin",
                platform_id="linkedin",
                display_name="Alex Smith",
                vanity_name="alex-smith-1",
                profile_url="https://www.linkedin.com/in/alex-smith-1",
            )
        )
        repo.add_identity(
            UnresolvedIdentity(
                identity_id="id-a2",
                project_id="Kevin",
                platform_id="linkedin",
                display_name="Alex Smith",
                vanity_name="alex-smith-2",
                profile_url="https://www.linkedin.com/in/alex-smith-2",
            )
        )
        # Same profile URL as id-a1, but different project -> MUST stay segregated
        repo.add_identity(
            UnresolvedIdentity(
                identity_id="id-b1",
                project_id="ZackKass",
                platform_id="linkedin",
                display_name="Alex Smith",
                vanity_name="alex-smith-1",
                profile_url="https://www.linkedin.com/in/alex-smith-1",
            )
        )
        # Same profile URL as id-a1 inside same project -> shares Person
        repo.add_identity(
            UnresolvedIdentity(
                identity_id="id-a1-dup",
                project_id="Kevin",
                platform_id="linkedin",
                display_name="Alex Smith",
                vanity_name="alex-smith-1",
                profile_url="https://www.linkedin.com/in/alex-smith-1/",
            )
        )

        service = EnricherService(repo)
        summary = service.run_backfill_scan()
        self.assertEqual(summary.identities_resolved, 4)
        self.assertEqual(len(repo.people), 3)
        self.assertEqual(repo.identities["id-a1"].person_id, repo.identities["id-a1-dup"].person_id)
        self.assertNotEqual(repo.identities["id-a1"].person_id, repo.identities["id-a2"].person_id)
        self.assertNotEqual(repo.identities["id-a1"].person_id, repo.identities["id-b1"].person_id)

    def test_spam_as_meta_concept_auto_runs_all_and_respects_human_override(self) -> None:
        repo = InMemoryEnrichmentRepository(seed_default_intents=True)
        t0 = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)
        ctx = ConversationContext(
            conversation_id="conv-spam-1",
            project_id="Kevin",
            platform_id="linkedin",
            subject="Quick question",
            revision=1,
            updated_at=t0,
            participants=[
                ConversationParticipantRecord(identity_id="id-sdr", display_name="Sam Rep")
            ],
            messages=[
                ConversationMessageRecord(
                    id="msg-s1",
                    author_display_name="Sam Rep",
                    content=(
                        "Quick question — are you the right person for SEO services and lead generation? "
                        "Book a 15-min call for guaranteed ROI on a partnership."
                    ),
                    updated_at=t0,
                )
            ],
        )
        repo.add_conversation(ctx)

        service = EnricherService(repo)
        summary = service.run_backfill_scan()
        self.assertEqual(summary.conversations_enriched, 1)

        assessment = repo.conversation_assessments["conv-spam-1"]
        self.assertTrue(assessment.is_spam)
        # Topical intents & reply suggestion still run automatically
        self.assertIn(
            "business_opportunity",
            {ci.intent_id for ci in repo.conversation_intents["conv-spam-1"]},
        )
        self.assertEqual(len(repo.reply_suggestions["conv-spam-1"]), 1)
        self.assertIn("pass", repo.reply_suggestions["conv-spam-1"][0].draft_text.lower())

        # Human clears spam flag -> subsequent rule/AI runs must NOT flip it back
        repo.record_spam_assessment(
            conversation_id="conv-spam-1",
            project_id="Kevin",
            input_revision=1,
            assessment=SpamAssessmentResult(is_spam=False, confidence=1.0, reason="Verified partner"),
            source=AssignmentSource.HUMAN,
            model_or_rule_version="human-review",
        )
        ctx.revision = 2
        service.run_backfill_scan()
        self.assertFalse(repo.conversation_assessments["conv-spam-1"].is_spam)
        self.assertEqual(repo.conversation_assessments["conv-spam-1"].spam_assignment_source, "human")

    def test_openai_analyzer_integration_and_failure_marking(self) -> None:
        repo = InMemoryEnrichmentRepository(seed_default_intents=True)
        t0 = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)
        ctx = ConversationContext(
            conversation_id="conv-ai-1",
            project_id="ZackKass",
            platform_id="linkedin",
            subject="Keynote in Austin",
            revision=1,
            updated_at=t0,
            participants=[ConversationParticipantRecord(identity_id="id-2", display_name="Maya Lin")],
            messages=[
                ConversationMessageRecord(
                    id="msg-a1",
                    author_display_name="Maya Lin",
                    content="Hi Zack, we'd love you to keynote Future Horizon Conference in Austin.",
                    updated_at=t0,
                )
            ],
        )
        repo.add_conversation(ctx)

        def ok_handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/v1/chat/completions")
            self.assertEqual(request.headers["authorization"], "Bearer test-sk-123")
            content = json.dumps(
                {
                    "intents": [
                        {
                            "intent_id": "speaking_request",
                            "confidence": 0.96,
                            "evidence": "keynote Future Horizon Conference",
                        },
                        {
                            "intent_id": "invented_hallucinated_intent",
                            "confidence": 0.99,
                            "evidence": "should be ignored",
                        },
                    ],
                    "spam": {
                        "is_spam": False,
                        "confidence": 0.97,
                        "reason": "Specific personal keynote invitation.",
                    },
                    "events": [
                        {
                            "name": "Future Horizon Conference",
                            "organization": "Future Horizon",
                            "location": "Austin",
                            "confidence": 0.94,
                            "evidence": "Future Horizon Conference in Austin",
                        }
                    ],
                    "reply": {
                        "draft_text": "Hi Maya, thanks for reaching out! Could you share the dates and audience details for Future Horizon Conference?",
                        "rationale": "Direct speaking inquiry with venue context.",
                    },
                }
            )
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": content}}]},
            )

        client = httpx.Client(transport=httpx.MockTransport(ok_handler))
        analyzer = OpenAIConversationAnalyzer(
            OpenAIConfig(api_key="test-sk-123", model="gpt-4o-mini"),
            client=client,
        )
        service = EnricherService(repo, openai_analyzer=analyzer)
        summary = service.run_backfill_scan()
        self.assertEqual(summary.conversations_enriched, 1)
        self.assertEqual(summary.conversations_failed, 0)

        intents = repo.conversation_intents["conv-ai-1"]
        self.assertEqual([i.intent_id for i in intents], ["speaking_request"])
        self.assertEqual(intents[0].assignment_source, "ai")
        self.assertEqual(len(repo.events), 1)
        ev = next(iter(repo.events.values()))
        self.assertEqual(ev.location, "Austin")
        self.assertEqual(repo.reply_suggestions["conv-ai-1"][0].assignment_source, "ai")

        # Simulate OpenAI API 500 error on new message -> marks state failed for retry
        ctx.messages.append(
            ConversationMessageRecord(
                id="msg-a2",
                author_display_name="Maya Lin",
                content="Dates are March 12-14.",
                updated_at=t0 + timedelta(minutes=5),
            )
        )

        def fail_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, json={"error": {"message": "upstream outage"}})

        fail_client = httpx.Client(transport=httpx.MockTransport(fail_handler))
        fail_analyzer = OpenAIConversationAnalyzer(
            OpenAIConfig(api_key="test-sk-123", model="gpt-4o-mini"),
            client=fail_client,
        )
        fail_service = EnricherService(repo, openai_analyzer=fail_analyzer)
        fail_summary = fail_service.run_backfill_scan()
        self.assertEqual(fail_summary.conversations_failed, 1)
        self.assertEqual(
            repo.entity_state[("Conversation", "conv-ai-1", CONVERSATION_ENRICHMENT_PIPELINE)]["status"],
            "failed",
        )

    def test_postgres_repository_auto_detection_queries(self) -> None:
        recorded_queries: list[tuple[str, object]] = []

        def make_conn(_dsn: str) -> _FakeConnection:
            fc = _FakeConnection()
            fc.queries = recorded_queries
            fc.conv_id_rows = [{"id": "conv-pg-1"}]
            fc.conv_detail_rows = [
                {
                    "id": "conv-pg-1",
                    "project_id": "ZackKass",
                    "platform_id": "linkedin",
                    "subject": "Advisory chat",
                    "revision": 1,
                    "updated_at": datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc),
                }
            ]
            fc.identity_rows = [
                {
                    "identity_id": "id-pg-1",
                    "project_id": "ZackKass",
                    "platform_id": "linkedin",
                    "person_id": None,
                    "identity_type": "person",
                    "username": "jdoe",
                    "vanity_name": "jdoe",
                    "display_name": "Jane Doe",
                    "profile_url": "https://www.linkedin.com/in/jdoe",
                }
            ]
            return fc

        repo = PostgresEnrichmentRepository(
            "postgresql://kass:kass@localhost:5432/kass_crm",
            connect_fn=make_conn,
        )
        convs = repo.find_conversations_needing_enrichment()
        idents = repo.find_identities_needing_resolution()

        self.assertEqual(len(convs), 1)
        self.assertEqual(convs[0].conversation_id, "conv-pg-1")
        self.assertEqual(len(idents), 1)
        self.assertEqual(idents[0].identity_id, "id-pg-1")

        conv_sql = next(
            sql for sql, _ in recorded_queries if "SELECT c.id" in sql
        )
        self.assertIn("COALESCE(c.conversation_type, 'direct_message') = 'direct_message'", conv_sql)
        self.assertIn("es.entity_id IS NULL", conv_sql)
        self.assertIn("c.revision > es.last_enriched_input_revision", conv_sql)
        self.assertIn("msg_agg.max_msg_updated_at", conv_sql)

        notifs = repo.find_notifications_needing_enrichment()
        self.assertEqual(notifs, [])
        notif_sql = next(
            sql for sql, _ in recorded_queries if "SELECT n.id" in sql
        )
        self.assertIn("FROM canonical.notifications n", notif_sql)
        self.assertIn("LEFT JOIN canonical.conversations rc", notif_sql)

        ident_sql = next(
            sql for sql, _ in recorded_queries if "FROM canonical.platform_identities pi" in sql
        )
        self.assertIn("pi.identity_type = 'person'", ident_sql)
        self.assertIn("pi.person_id IS NULL", ident_sql)

    def test_postgres_resolve_identity_avoids_untyped_null_params(self) -> None:
        class _ResolveCursor:
            def __init__(self, queries: list[tuple[str, object]]) -> None:
                self._queries = queries
                self._next_one = None

            def __enter__(self):
                return self

            def __exit__(self, *args) -> None:
                return None

            def execute(self, sql: str, params=None) -> None:
                self._queries.append((sql, params))
                if "FROM canonical.platform_identities" in sql and "WHERE id = %s" in sql:
                    self._next_one = {
                        "id": "id-only-vanity",
                        "project_id": "Default",
                        "person_id": None,
                        "username": None,
                        "vanity_name": "jane-doe",
                        "display_name": "Jane Doe",
                        "profile_url": None,
                    }
                elif "COALESCE(MAX(revision), 0)" in sql:
                    self._next_one = {"max_rev": 0}
                else:
                    self._next_one = None

            def fetchone(self):
                return self._next_one

        class _ResolveConn:
            def __init__(self) -> None:
                self.queries: list[tuple[str, object]] = []

            def cursor(self):
                return _ResolveCursor(self.queries)

            def commit(self) -> None:
                return None

            def rollback(self) -> None:
                return None

            def close(self) -> None:
                return None

        conn = _ResolveConn()
        repo = PostgresEnrichmentRepository(
            "postgresql://kass:kass@localhost:5432/kass_crm",
            connect_fn=lambda _dsn: conn,
        )
        ident = UnresolvedIdentity(
            identity_id="id-only-vanity",
            project_id="Default",
            platform_id="linkedin",
            vanity_name="jane-doe",
            display_name="Jane Doe",
            profile_url=None,
        )
        person, change = repo.resolve_identity_to_person(
            ident, source=AssignmentSource.RULE, model_or_rule_version="person-resolver-v1"
        )
        self.assertEqual(person.name, "Jane Doe")
        self.assertIsNotNone(change)
        match_queries = [
            (sql, params)
            for sql, params in conn.queries
            if "JOIN canonical.people p" in sql
        ]
        self.assertEqual(len(match_queries), 1)
        sql, params = match_queries[0]
        self.assertNotIn("%s IS NOT NULL", sql)
        self.assertNotIn(None, params)

    def test_person_resolution_and_db_repair_humanize_url_names(self) -> None:
        # 1. Resolving an identity whose display_name was saved as a raw URL
        repo = InMemoryEnrichmentRepository(seed_default_intents=True)
        repo.add_identity(
            UnresolvedIdentity(
                identity_id="id-url-1",
                project_id="ZackKass_LinkedIn",
                platform_id="linkedin",
                vanity_name="lorin-reisner-06223a121",
                display_name="https://www.linkedin.com/in/lorin-reisner-06223a121?utm_source=share",
                profile_url="https://www.linkedin.com/in/lorin-reisner-06223a121?utm_source=share",
            )
        )
        person, _ = repo.resolve_identity_to_person(
            repo.identities["id-url-1"],
            source=AssignmentSource.RULE,
            model_or_rule_version="person-resolver-v1",
        )
        self.assertEqual(person.name, "Lorin Reisner")

        # 2. Repairing existing corrupted rows in Postgres
        class _RepairCursor:
            def __init__(self, conn: "_RepairConn", state: dict) -> None:
                self._conn = conn
                self._state = state
                self._rows: list[dict] = []
                self.rowcount = 0

            def __enter__(self):
                return self

            def __exit__(self, *args) -> None:
                return None

            def execute(self, sql: str, params=None) -> None:
                if self._conn.closed:
                    raise RuntimeError("the connection is closed")
                self._state["queries"].append((sql, params))
                self.rowcount = 0
                if "FROM canonical.platform_identities" in sql and "display_name ~*" in sql:
                    self._rows = list(self._state["bad_idents"])
                elif "UPDATE canonical.platform_identities" in sql and "SET display_name = %s" in sql:
                    clean_d, clean_p, clean_v, ident_id = params
                    self._state["updated_idents"][ident_id] = (clean_d, clean_p, clean_v)
                elif "FROM canonical.people" in sql and "WHERE name ~*" in sql:
                    self._rows = list(self._state["bad_people"])
                elif "FROM canonical.platform_identities" in sql and "WHERE person_id = %s" in sql:
                    self._rows = list(self._state["linked_idents"].get(params[0], []))
                elif "FROM canonical.platform_connections pc" in sql:
                    self._rows = list(self._state.get("conn_rows", []))
                elif "FROM canonical.platform_identities pi" in sql and "LEFT JOIN canonical.people p" in sql:
                    self._rows = list(self._state.get("owner_idents", []))
                elif "UPDATE canonical.platform_identities" in sql and "SET person_id = %s" in sql:
                    self.rowcount = len(params[1])
                    self._state["repointed_owners"].append(params)
                elif "SELECT 1 FROM canonical.platform_identities WHERE person_id = %s" in sql:
                    self._rows = []
                elif "DELETE FROM canonical.people WHERE id = %s" in sql:
                    self._state["deleted_people"].append(params[0])
                elif "FROM enrichment.events" in sql and "ORDER BY created_at ASC" in sql:
                    self._rows = list(self._state.get("events", []))
                elif "DELETE FROM enrichment.events WHERE id = %s" in sql:
                    self._state["deleted_events"].append(params[0])
                elif "JOIN canonical.people p" in sql:
                    self._rows = []
                elif "UPDATE canonical.people SET name = %s WHERE id = %s" in sql:
                    self._state["renamed_people"][params[1]] = params[0]
                elif "UPDATE canonical.people" in sql and "SET name = %s" in sql:
                    self._state["renamed_people"][params[1]] = params[0]
                else:
                    self._rows = []

            def fetchall(self) -> list[dict]:
                return list(self._rows)

            def fetchone(self):
                return self._rows[0] if self._rows else None

        class _RepairConn:
            def __init__(self, state: dict) -> None:
                self._state = state
                self.closed = False

            def cursor(self):
                if self.closed:
                    raise RuntimeError("the connection is closed")
                return _RepairCursor(self, self._state)

            def commit(self) -> None:
                return None

            def rollback(self) -> None:
                return None

            def close(self) -> None:
                self.closed = True

        state = {
            "queries": [],
            "bad_idents": [
                {
                    "id": "ident-bad-1",
                    "display_name": "https://www.linkedin.com/in/julia-b%C3%B6sch?utm_source=share",
                    "vanity_name": "julia-b%C3%B6sch",
                    "profile_url": "https://www.linkedin.com/in/julia-b%C3%B6sch?utm_source=share",
                }
            ],
            "updated_idents": {},
            "bad_people": [
                {
                    "id": "person-bad-1",
                    "project_id": "ZackKass_LinkedIn",
                    "name": "https://www.linkedin.com/in/julia-b%C3%B6sch?utm_source=share",
                }
            ],
            "linked_idents": {
                "person-bad-1": [
                    {
                        "id": "ident-bad-1",
                        "platform_id": "linkedin",
                        "username": None,
                        "vanity_name": "julia-bösch",
                        "display_name": None,
                        "profile_url": "https://www.linkedin.com/in/julia-bösch",
                    }
                ]
            },
            "renamed_people": {},
            "conn_rows": [
                {
                    "project_id": "ZackKass_LinkedIn",
                    "platform_id": "linkedin",
                    "account_identity_id": "552ffc30-vanity",
                    "conn_external_id": "ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY",
                }
            ],
            "owner_idents": [
                {
                    "id": "552ffc30-vanity",
                    "person_id": "fe4913a4-slug",
                    "display_name": "zackkass",
                    "vanity_name": "zackkass",
                    "username": None,
                    "profile_url": "https://www.linkedin.com/in/zackkass",
                    "person_name": "zackkass",
                },
                {
                    "id": "67c3346f-native",
                    "person_id": "f001727e-full",
                    "display_name": "Zack Kass",
                    "vanity_name": None,
                    "username": None,
                    "profile_url": "https://www.linkedin.com/in/ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY",
                    "person_name": "Zack Kass",
                },
            ],
            "repointed_owners": [],
            "deleted_people": [],
            "events": [
                {
                    "id": "ev-1",
                    "project_id": "ZackKass_LinkedIn",
                    "name": "Digital Now",
                    "organization": None,
                    "location": None,
                    "normalized_name": None,
                },
                {
                    "id": "ev-2",
                    "project_id": "ZackKass_LinkedIn",
                    "name": "Digital Now, 6th edition",
                    "organization": None,
                    "location": None,
                    "normalized_name": None,
                },
            ],
            "deleted_events": [],
        }
        pg_repo = PostgresEnrichmentRepository(
            "postgresql://kass:kass@localhost:5432/kass_crm",
            connect_fn=lambda _dsn: _RepairConn(state),
        )
        repaired = pg_repo.repair_corrupted_person_names()
        self.assertEqual(repaired["identities_cleaned"], 1)
        self.assertEqual(repaired["people_renamed"], 1)
        self.assertEqual(repaired["people_merged"], 0)
        self.assertEqual(repaired["owner_people_merged"], 1)
        self.assertEqual(state["deleted_people"], ["fe4913a4-slug"])
        self.assertEqual(repaired["events_merged"], 1)
        self.assertEqual(state["deleted_events"], ["ev-2"])
        self.assertEqual(
            state["updated_idents"]["ident-bad-1"],
            (None, "https://www.linkedin.com/in/julia-bösch", "julia-bösch"),
        )
        self.assertEqual(state["renamed_people"]["person-bad-1"], "Julia Bösch")

    def test_extended_taxonomy_other_review_llm_description_and_idempotent_reprocessing(self) -> None:
        repo = InMemoryEnrichmentRepository(seed_default_intents=True)
        # Verify all 9 legacy intents + 176 extended dotted intents = 185 enabled intents
        self.assertEqual(len(repo.intents), 185)
        self.assertIn("speaking_request", repo.intents)
        self.assertIn("speaking_request.keynote", repo.intents)
        self.assertIn("vendor_pitch.software_sales", repo.intents)
        self.assertIn("other_review.ambiguous", repo.intents)
        self.assertIn("other_review.multi_topic", repo.intents)
        self.assertIn("other_review.unclassified", repo.intents)

        t0 = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
        ctx = ConversationContext(
            conversation_id="conv-reprocess-1",
            project_id="ZackKass",
            platform_id="linkedin",
            subject="Following up",
            revision=1,
            updated_at=t0,
            participants=[ConversationParticipantRecord(identity_id="id-r1", display_name="Pat Lee")],
            messages=[
                ConversationMessageRecord(
                    id="msg-r1",
                    author_display_name="Pat Lee",
                    content="Hey Zack, wanted to circle back on our earlier thread about Tuesday.",
                    updated_at=t0,
                )
            ],
        )
        repo.add_conversation(ctx)
        # Seed a human-verified intent that MUST survive any future AI reprocessing
        repo.assign_intent(
            conversation_id="conv-reprocess-1",
            intent_id="general_networking.reconnection",
            source=AssignmentSource.HUMAN,
            input_revision=1,
            project_id="ZackKass",
            confidence=1.0,
            evidence="Manually tagged by staff",
            model_or_rule_version="human-review",
        )

        # Pass 1 (OpenAI returns other_review.ambiguous with llm_description)
        def pass1_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "intents": [
                                            {
                                                "intent_id": "other_review.ambiguous",
                                                "confidence": 0.72,
                                                "evidence": "circle back on our earlier thread about Tuesday",
                                                "llm_description": "Sender wants to follow up on an unspecified Tuesday discussion with no clear ask.",
                                            }
                                        ],
                                        "spam": {"is_spam": False, "confidence": 0.9, "reason": "Personal follow-up"},
                                        "events": [],
                                        "reply": {"draft_text": "Hi Pat, happy to help—could you remind me what you had in mind for Tuesday?", "rationale": "Clarifies vague follow-up."},
                                    }
                                )
                            }
                        }
                    ]
                },
            )

        analyzer1 = OpenAIConversationAnalyzer(
            OpenAIConfig(api_key="test-sk", model="gpt-4o-mini"),
            client=httpx.Client(transport=httpx.MockTransport(pass1_handler)),
        )
        service1 = EnricherService(repo, openai_analyzer=analyzer1)
        s1 = service1.run_backfill_scan(force=True)
        self.assertEqual(s1.conversations_enriched, 1)
        by_id_1 = {ci.intent_id: ci for ci in repo.conversation_intents["conv-reprocess-1"]}
        self.assertEqual(set(by_id_1.keys()), {"general_networking.reconnection", "other_review.ambiguous"})
        self.assertEqual(
            by_id_1["other_review.ambiguous"].llm_description,
            "Sender wants to follow up on an unspecified Tuesday discussion with no clear ask.",
        )

        # Pass 2 (Re-run identical force scan -> zero duplicate rows and zero extra changes)
        s2 = service1.run_backfill_scan(force=True)
        self.assertEqual(s2.conversations_enriched, 1)
        self.assertEqual(s2.changes_emitted, 0)
        self.assertEqual(len(repo.conversation_intents["conv-reprocess-1"]), 2)

        # Pass 3 (Reprocess after new detail clarifies it's a keynote speaking request ->
        # prunes stale AI other_review.ambiguous, adds speaking_request.keynote with llm_description=None,
        # and keeps human-assigned general_networking.reconnection intact!)
        def pass3_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "intents": [
                                            {
                                                "intent_id": "speaking_request.keynote",
                                                "confidence": 0.95,
                                                "evidence": "invite you as keynote speaker",
                                                "llm_description": "Should be ignored for non-other_review intents",
                                            }
                                        ],
                                        "spam": {"is_spam": False, "confidence": 0.9, "reason": "Direct event invite"},
                                        "events": [],
                                        "reply": {"draft_text": "Hi Pat, thanks for the keynote invite! Please share the event dates and details.", "rationale": "Keynote request."},
                                    }
                                )
                            }
                        }
                    ]
                },
            )

        analyzer3 = OpenAIConversationAnalyzer(
            OpenAIConfig(api_key="test-sk", model="gpt-4o-mini"),
            client=httpx.Client(transport=httpx.MockTransport(pass3_handler)),
        )
        service3 = EnricherService(repo, openai_analyzer=analyzer3)
        s3 = service3.run_backfill_scan(force=True)
        self.assertEqual(s3.conversations_enriched, 1)
        by_id_3 = {ci.intent_id: ci for ci in repo.conversation_intents["conv-reprocess-1"]}
        self.assertEqual(set(by_id_3.keys()), {"general_networking.reconnection", "speaking_request.keynote"})
        self.assertEqual(by_id_3["general_networking.reconnection"].assignment_source, "human")
        self.assertIsNone(by_id_3["speaking_request.keynote"].llm_description)

    def test_postgres_assign_intent_persists_llm_description_and_syncs_stale_rows(self) -> None:
        recorded: dict = {
            "existing": None,
            "inserted": [],
            "updated": [],
            "deleted": [],
        }

        class _IntentCursor:
            def __init__(self) -> None:
                self._one = None
                self._many = []

            def __enter__(self):
                return self

            def __exit__(self, *args) -> None:
                return None

            def execute(self, sql: str, params=None) -> None:
                norm = " ".join(sql.split())
                self._one = None
                self._many = []
                if "FROM enrichment.intents WHERE id = %s" in norm:
                    self._one = {"id": params[0], "enabled": True}
                elif "FROM enrichment.conversation_intents WHERE conversation_id = %s AND intent_id = %s" in norm:
                    self._one = recorded["existing"]
                elif norm.startswith("INSERT INTO enrichment.conversation_intents"):
                    recorded["inserted"].append(params)
                elif norm.startswith("UPDATE enrichment.conversation_intents"):
                    recorded["updated"].append(params)
                elif norm.startswith("DELETE FROM enrichment.conversation_intents"):
                    recorded["deleted"].append(params)
                    self._many = [{"intent_id": "other_review"}]
                elif "COALESCE(MAX(revision), 0)" in norm:
                    self._one = {"max_rev": 0}

            def fetchone(self):
                return self._one

            def fetchall(self):
                return list(self._many)

        class _IntentConn:
            def cursor(self):
                return _IntentCursor()

            def commit(self) -> None:
                return None

            def rollback(self) -> None:
                return None

            def close(self) -> None:
                return None

        pg_repo = PostgresEnrichmentRepository(
            "postgresql://kass:kass@localhost:5432/kass_crm",
            connect_fn=lambda _dsn: _IntentConn(),
        )

        # Insert other_review.unclassified with llm_description
        ch1 = pg_repo.assign_intent(
            conversation_id="conv-pg-other",
            intent_id="other_review.unclassified",
            source=AssignmentSource.AI,
            input_revision=1,
            project_id="ZackKass",
            confidence=0.6,
            evidence="Vague intro",
            llm_description="Sender asks to collaborate on an unspecified creative project.",
            model_or_rule_version="openai:gpt-4o-mini",
        )
        self.assertIsNotNone(ch1)
        self.assertEqual(len(recorded["inserted"]), 1)
        self.assertEqual(
            recorded["inserted"][0][7],
            "Sender asks to collaborate on an unspecified creative project.",
        )

        # Idempotent re-run with same llm_description -> returns None, no UPDATE
        recorded["existing"] = {
            "assignment_source": "ai",
            "confidence": 0.6,
            "evidence": "Vague intro",
            "llm_description": "Sender asks to collaborate on an unspecified creative project.",
        }
        ch2 = pg_repo.assign_intent(
            conversation_id="conv-pg-other",
            intent_id="other_review.unclassified",
            source=AssignmentSource.AI,
            input_revision=2,
            project_id="ZackKass",
            confidence=0.6,
            evidence="Vague intro",
            llm_description="Sender asks to collaborate on an unspecified creative project.",
            model_or_rule_version="openai:gpt-4o-mini",
        )
        self.assertIsNone(ch2)
        self.assertEqual(len(recorded["updated"]), 0)

        # Prune stale non-human intents
        pruned = pg_repo.sync_non_human_intents(
            conversation_id="conv-pg-other",
            keep_intent_ids=["other_review.unclassified"],
            project_id="ZackKass",
            input_revision=2,
            source=AssignmentSource.AI,
            model_or_rule_version="openai:gpt-4o-mini",
        )
        self.assertEqual(len(pruned), 1)
        self.assertEqual(pruned[0].evidence, "removed stale intent: other_review")
        self.assertEqual(recorded["deleted"][0], ("conv-pg-other", "human", ["other_review.unclassified"]))

    def test_openai_400_error_surfaces_details_and_logs_immediately(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "message": "Invalid parameter: 'response_format' of type 'json_object' is not supported with this model.",
                        "type": "invalid_request_error",
                        "param": "response_format",
                        "code": "invalid_value",
                    }
                },
            )

        t0 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        repo = InMemoryEnrichmentRepository(seed_default_intents=True)
        repo.add_conversation(
            ConversationContext(
                conversation_id="conv-err-400",
                project_id="ZackKass_LinkedIn",
                platform_id="linkedin",
                subject="Alice Example",
                revision=1,
                updated_at=t0,
                participants=[
                    ConversationParticipantRecord(
                        identity_id="id-alice",
                        display_name="Alice Example",
                        vanity_name="alice-example",
                    )
                ],
                messages=[
                    ConversationMessageRecord(
                        id="m-1",
                        author_identity_id="id-alice",
                        author_display_name="Alice Example",
                        content="Can we invite you to give a keynote next month?",
                        updated_at=t0,
                    )
                ],
            )
        )
        client = httpx.Client(transport=httpx.MockTransport(handler))
        analyzer = OpenAIConversationAnalyzer(
            OpenAIConfig(api_key="test-key", model="gpt-6-luna"),
            client=client,
        )
        with self.assertRaises(OpenAIAPIError) as exc_ctx:
            analyzer.analyze_conversation(
                repo.conversations["conv-err-400"],
                repo.list_enabled_intents(),
            )
        self.assertEqual(exc_ctx.exception.status_code, 400)
        self.assertEqual(exc_ctx.exception.model, "gpt-6-luna")
        self.assertEqual(exc_ctx.exception.error_param, "response_format")
        self.assertEqual(exc_ctx.exception.error_code, "invalid_value")

        service = EnricherService(repo, openai_analyzer=analyzer)

        with self.assertLogs("kass_enricher", level="ERROR") as captured:
            summary = service.run_backfill_scan(force=True)

        self.assertEqual(summary.conversations_found, 1)
        self.assertEqual(summary.conversations_enriched, 0)
        self.assertEqual(summary.conversations_failed, 1)
        self.assertEqual(len(summary.errors), 1)
        err_text = summary.errors[0]
        self.assertIn("400", err_text)
        self.assertIn("gpt-6-luna", err_text)
        self.assertIn("param=response_format", err_text)
        self.assertIn("code=invalid_value", err_text)
        self.assertIn("response_format", err_text)

        state = repo.entity_state[("Conversation", "conv-err-400", CONVERSATION_ENRICHMENT_PIPELINE)]
        self.assertEqual(state["status"], "failed")
        self.assertIn("param=response_format", state["error_message"])
        self.assertTrue(any("conv-err-400" in line and "param=response_format" in line for line in captured.output))

    def test_openai_proactively_omits_temperature_for_gpt6_models(self) -> None:
        from kass_enricher.openai_client import clear_openai_model_caches

        clear_openai_model_caches()
        seen_bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            seen_bodies.append(payload)
            self.assertNotIn("temperature", payload)
            content = json.dumps(
                {
                    "intents": [
                        {
                            "intent_id": "speaking_request.keynote",
                            "confidence": 0.94,
                            "evidence": "give a keynote",
                            "llm_description": None,
                        }
                    ],
                    "spam": {"is_spam": False, "confidence": 0.02, "reason": "Genuine invitation"},
                    "events": [],
                    "reply": {"draft_text": "Thanks for reaching out!", "rationale": "Polite reply"},
                }
            )
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

        t0 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        client = httpx.Client(transport=httpx.MockTransport(handler))
        analyzer = OpenAIConversationAnalyzer(
            OpenAIConfig(api_key="test-key", model="gpt-6-luna"),
            client=client,
        )
        context = ConversationContext(
            conversation_id="conv-gpt6-no-temp",
            project_id="ZackKass_LinkedIn",
            platform_id="linkedin",
            subject="Alice Example",
            revision=1,
            updated_at=t0,
            participants=[
                ConversationParticipantRecord(
                    identity_id="id-alice",
                    display_name="Alice Example",
                    vanity_name="alice-example",
                )
            ],
            messages=[
                ConversationMessageRecord(
                    id="m-1",
                    author_identity_id="id-alice",
                    author_display_name="Alice Example",
                    content="Can we invite you to give a keynote next month?",
                    updated_at=t0,
                )
            ],
        )
        intents = InMemoryEnrichmentRepository(seed_default_intents=True).list_enabled_intents()
        with self.assertLogs("kass_enricher.openai_client", level="INFO") as captured:
            analyzer.analyze_conversation(context, intents)
            analyzer.analyze_conversation(context, intents)

        self.assertEqual(len(seen_bodies), 2)
        info_lines = [line for line in captured.output if "omitting custom 'temperature'" in line]
        self.assertEqual(len(info_lines), 1)
        self.assertFalse(any("WARNING" in line for line in captured.output))

    def test_openai_400_temperature_rejection_caches_model_and_retries_once(self) -> None:
        from kass_enricher.openai_client import clear_openai_model_caches

        clear_openai_model_caches()
        seen_bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            seen_bodies.append(payload)
            if len(seen_bodies) == 1:
                self.assertIn("temperature", payload)
                return httpx.Response(
                    400,
                    json={
                        "error": {
                            "message": "Unsupported value: 'temperature' does not support 0.2 with this model.",
                            "type": "invalid_request_error",
                            "param": "temperature",
                            "code": "unsupported_value",
                        }
                    },
                )
            self.assertNotIn("temperature", payload)
            if "executive CRM report entries" in payload["messages"][0]["content"]:
                content = json.dumps(
                    {
                        "summary": "Keynote invite from Alice pending reply.",
                        "stale_with_open_agenda": True,
                        "open_agenda_note": "Awaiting reply",
                    }
                )
            else:
                content = json.dumps(
                    {
                        "intents": [
                            {
                                "intent_id": "speaking_request.keynote",
                                "confidence": 0.94,
                                "evidence": "give a keynote",
                                "llm_description": None,
                            }
                        ],
                        "spam": {"is_spam": False, "confidence": 0.02, "reason": "Genuine invitation"},
                        "events": [],
                        "reply": {"draft_text": "Thanks for reaching out!", "rationale": "Polite reply"},
                    }
                )
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

        t0 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        client = httpx.Client(transport=httpx.MockTransport(handler))
        config = OpenAIConfig(api_key="test-key", model="custom-reasoning-v1")
        analyzer = OpenAIConversationAnalyzer(config, client=client)
        context = ConversationContext(
            conversation_id="conv-temp-retry",
            project_id="ZackKass_LinkedIn",
            platform_id="linkedin",
            subject="Alice Example",
            revision=1,
            updated_at=t0,
            participants=[
                ConversationParticipantRecord(
                    identity_id="id-alice",
                    display_name="Alice Example",
                    vanity_name="alice-example",
                )
            ],
            messages=[
                ConversationMessageRecord(
                    id="m-1",
                    author_identity_id="id-alice",
                    author_display_name="Alice Example",
                    content="Can we invite you to give a keynote next month?",
                    updated_at=t0,
                )
            ],
        )

        intents = InMemoryEnrichmentRepository(seed_default_intents=True).list_enabled_intents()
        with self.assertLogs("kass_enricher.openai_client", level="WARNING") as captured:
            result = analyzer.analyze_conversation(context, intents)

        self.assertEqual(len(seen_bodies), 2)
        self.assertEqual(result.intents[0].intent_id, "speaking_request.keynote")
        self.assertTrue(any("caching model capability" in line.lower() for line in captured.output))

        # Subsequent call (including OpenAIOneLinerGenerator) uses cached capability without hitting 400 again.
        from kass_enricher.one_liners import ConversationOneLinerInput, OpenAIOneLinerGenerator

        generator = OpenAIOneLinerGenerator(config, client=client)
        one_liner = generator.generate_one_liner(
            ConversationOneLinerInput(
                ctx=context,
                intent_ids=("speaking_request.keynote",),
                intent_names=("Keynote address",),
            ),
            use_openai=True,
            now_utc=datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(len(seen_bodies), 3)
        self.assertEqual(one_liner.summary, "Keynote invite from Alice pending reply.")
        self.assertTrue(one_liner.stale_with_open_agenda)

    def test_action_classifier_and_event_canonicalization(self) -> None:
        from kass_enricher.pipelines.event_correlator import normalize_event_name

        self.assertEqual(
            normalize_event_name("Digital Now, 6th edition"),
            ("Digital Now", "digital now", None),
        )
        self.assertEqual(
            normalize_event_name("Pattern's Accelerate conference"),
            ("Accelerate conference", "accelerate", "Pattern"),
        )
        self.assertEqual(
            normalize_event_name("Vartech conference")[1],
            normalize_event_name("Vartech")[1],
        )

        t0 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        repo = InMemoryEnrichmentRepository(seed_default_intents=True)
        self.assertIn("endorsement_request.reader_book_review", repo.intents)

        ctx = ConversationContext(
            conversation_id="conv-act-1",
            project_id="ZackKass_LinkedIn",
            platform_id="linkedin",
            subject="Eva Bandelj",
            revision=1,
            updated_at=t0,
            participants=[
                ConversationParticipantRecord(
                    identity_id="id-zack",
                    display_name="Zack Kass",
                ),
                ConversationParticipantRecord(
                    identity_id="id-eva",
                    display_name="Eva Bandelj",
                ),
            ],
            messages=[
                ConversationMessageRecord(
                    id="m-in",
                    author_identity_id="id-eva",
                    author_display_name="Eva Bandelj",
                    content="Could we confirm your speaking fee for Digital Now, 6th edition?",
                    updated_at=t0,
                ),
                ConversationMessageRecord(
                    id="m-out",
                    author_identity_id="id-zack",
                    author_display_name="Zack Kass",
                    content="I'll check with my team and send the quote shortly.",
                    updated_at=t0 + timedelta(hours=1),
                ),
            ],
            owner_identity_ids=frozenset({"id-zack"}),
        )
        repo.add_conversation(ctx)

        def handler(request: httpx.Request) -> httpx.Response:
            content = json.dumps(
                {
                    "intents": [
                        {
                            "intent_id": "engagement_coordination.fee_negotiation",
                            "confidence": 0.92,
                            "evidence": "confirm your speaking fee",
                            "llm_description": None,
                        }
                    ],
                    "spam": {"is_spam": False, "confidence": 0.05, "reason": "Direct event inquiry"},
                    "events": [
                        {
                            "name": "Digital Now, 6th edition",
                            "organization": None,
                            "location": None,
                            "confidence": 0.9,
                            "evidence": "Digital Now, 6th edition",
                        }
                    ],
                    "action": {
                        "owner": "owner",
                        "status": "awaiting_our_reply",
                        "summary": "Send speaking fee quote to Eva.",
                        "evidence_message_index": 1,
                        "due_at_iso": None,
                        "confidence": 0.91,
                    },
                    "reply": {"draft_text": "Here is our fee schedule...", "rationale": "Provide quote"},
                }
            )
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        analyzer = OpenAIConversationAnalyzer(
            OpenAIConfig(api_key="test-key", model="gpt-6-luna"),
            client=client,
        )
        service = EnricherService(repo, openai_analyzer=analyzer)
        summary = service.run_backfill_scan(force=True)
        self.assertEqual(summary.conversations_enriched, 1)

        action_row = repo.conversation_actions["conv-act-1"]
        self.assertEqual(action_row["action_owner"], "owner")
        self.assertEqual(action_row["action_status"], "awaiting_our_reply")
        self.assertEqual(action_row["action_evidence_message_id"], "m-out")
        self.assertEqual(action_row["last_message_direction"], "outbound")

        # Event was canonicalized to "Digital Now" without ", 6th edition"
        self.assertEqual(len(repo.events), 1)
        self.assertEqual(next(iter(repo.events.values())).name, "Digital Now")

        # Human override on action_assessment is preserved on re-enrichment
        from kass_enricher.models import ActionAssessmentResult

        repo.record_action_assessment(
            conversation_id="conv-act-1",
            project_id="ZackKass_LinkedIn",
            input_revision=1,
            action=ActionAssessmentResult(
                action_owner="staff",
                action_status="completed",
                action_summary="Quote sent by assistant.",
                action_evidence_message_id="m-out",
                last_message_direction="outbound",
            ),
            source=AssignmentSource.HUMAN,
            model_or_rule_version="human",
        )
        service.run_backfill_scan(force=True)
        self.assertEqual(repo.conversation_actions["conv-act-1"]["action_owner"], "staff")
        self.assertEqual(repo.conversation_actions["conv-act-1"]["action_status"], "completed")

    def test_notification_enrichment_rule_openai_human_override_and_person_isolation(self) -> None:
        repo = InMemoryEnrichmentRepository(seed_default_intents=True)
        t0 = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
        # Actor (person) + Mentioned org must behave strictly as person vs organization in PersonResolver
        repo.add_identity(
            UnresolvedIdentity(
                identity_id="ident-actor-ryan",
                project_id="ZackKass_LinkedIn",
                platform_id="linkedin",
                identity_type="person",
                vanity_name="ryan-kelly",
                display_name="Ryan Kelly",
                profile_url="https://www.linkedin.com/in/ryan-kelly",
            )
        )
        repo.add_identity(
            UnresolvedIdentity(
                identity_id="ident-mention-wsj",
                project_id="ZackKass_LinkedIn",
                platform_id="linkedin",
                identity_type="organization",
                vanity_name="wall-street-journal",
                display_name="The Wall Street Journal",
                profile_url="https://www.linkedin.com/company/wall-street-journal",
            )
        )
        nctx = NotificationContext(
            notification_id="notif-1",
            project_id="ZackKass_LinkedIn",
            platform_id="linkedin",
            recipient_identity_id="ident-zack",
            actor_identity_id="ident-actor-ryan",
            actor_display_name="Ryan Kelly",
            actor_vanity_name="ryan-kelly",
            actor_profile_url="https://www.linkedin.com/in/ryan-kelly",
            notification_type="mention",
            summary="Ryan Kelly mentioned you in a post. 14 reactions 1h",
            target_url="https://www.linkedin.com/feed/update/urn:li:activity:7538981316499906560/",
            related_object_type="Conversation",
            related_object_id="conv-post-1",
            related_post_content="[feed_post] Ryan Kelly: Big fan of your book, @Zack Kass — great keynote!",
            mentioned_names=("Zack Kass", "The Wall Street Journal"),
            revision=1,
            updated_at=t0,
            created_at=t0,
        )
        repo.add_notification(nctx)

        # 1. Rule-based backfill resolves person identity ONLY (skipping organization), enriches notification, and is idempotent
        rule_service = EnricherService(repo)
        rule_summary = rule_service.run_backfill_scan()
        self.assertEqual(rule_summary.identities_found, 1)
        self.assertEqual(rule_summary.identities_resolved, 1)
        self.assertEqual(len(repo.people), 1)
        self.assertEqual(next(iter(repo.people.values())).name, "Ryan Kelly")
        self.assertEqual(rule_summary.notifications_found, 1)
        self.assertEqual(rule_summary.notifications_enriched, 1)
        self.assertEqual(
            {ni.intent_id for ni in repo.notification_intents["notif-1"]},
            {"speaking_request", "fan_mail", "social_engagement.post_mention"},
        )
        self.assertEqual(
            repo.entity_state[("Notification", "notif-1", NOTIFICATION_ENRICHMENT_PIPELINE)]["status"],
            "succeeded",
        )
        self.assertEqual(rule_service.run_backfill_scan().notifications_found, 0)

        # 2. When linked post content updates later, backfill auto-detects and re-enriches via OpenAI (including other_review llm_description)
        nctx.related_conversation_updated_at = t0 + timedelta(minutes=10)
        ai_calls: list[str] = []

        def ai_handler(request: httpx.Request) -> httpx.Response:
            ai_calls.append(request.url.path)
            content = json.dumps(
                {
                    "intents": [
                        {
                            "intent_id": "fan_mail.reader_feedback",
                            "confidence": 0.93,
                            "evidence": "Big fan of your book",
                            "llm_description": None,
                        },
                        {
                            "intent_id": "other_review.unclassified",
                            "confidence": 0.62,
                            "evidence": "Public WSJ tag alongside book praise",
                            "llm_description": "Press-adjacent reader shoutout tagging both Zack and WSJ.",
                        },
                    ],
                    "spam": {"is_spam": False, "confidence": 0.95, "reason": "Authentic reader mention"},
                    "events": [],
                    "action": {
                        "owner": "owner",
                        "status": "awaiting_our_reply",
                        "summary": "Like or leave a thank-you comment on Ryan's post.",
                        "evidence_message_index": None,
                        "due_at_iso": None,
                        "confidence": 0.88,
                    },
                    "reply": {"draft_text": "Thanks so much, Ryan!", "rationale": "Warm acknowledgment"},
                }
            )
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

        ai_client = httpx.Client(transport=httpx.MockTransport(ai_handler))
        ai_service = EnricherService(
            repo,
            openai_analyzer=OpenAIConversationAnalyzer(
                OpenAIConfig(api_key="test-key", model="gpt-6-luna"),
                client=ai_client,
            ),
        )
        ai_summary = ai_service.run_backfill_scan()
        self.assertEqual(len(ai_calls), 1)
        self.assertEqual(ai_summary.notifications_enriched, 1)
        intents_by_id = {ni.intent_id: ni for ni in repo.notification_intents["notif-1"]}
        self.assertEqual(set(intents_by_id), {"fan_mail.reader_feedback", "other_review.unclassified"})
        self.assertEqual(
            intents_by_id["other_review.unclassified"].llm_description,
            "Press-adjacent reader shoutout tagging both Zack and WSJ.",
        )
        self.assertEqual(repo.notification_assessments["notif-1"].action_owner, "owner")
        self.assertFalse(repo.notification_assessments["notif-1"].is_spam)

        # 3. Human spam override & intent override survive subsequent AI --force runs
        repo.record_notification_assessment(
            notification_id="notif-1",
            project_id="ZackKass_LinkedIn",
            input_revision=1,
            spam=SpamAssessmentResult(is_spam=True, confidence=1.0, reason="Staff marked promotional"),
            action=ActionAssessmentResult(
                action_owner="none", action_status="no_action", action_summary="Marked spam by staff"
            ),
            source=AssignmentSource.HUMAN,
            model_or_rule_version="human",
        )
        repo.assign_notification_intent(
            notification_id="notif-1",
            intent_id="testimonial.book_review",
            source=AssignmentSource.HUMAN,
            input_revision=1,
            project_id="ZackKass_LinkedIn",
        )
        ai_service.run_backfill_scan(force=True)
        self.assertTrue(repo.notification_assessments["notif-1"].is_spam)
        self.assertIn("testimonial.book_review", {ni.intent_id for ni in repo.notification_intents["notif-1"]})


if __name__ == "__main__":
    unittest.main()
