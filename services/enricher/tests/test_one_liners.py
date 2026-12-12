from __future__ import annotations

import csv
from datetime import datetime, timezone
import io
import json
import unittest

import httpx

from kass_enricher.models import (
    ConversationContext,
    ConversationMessageRecord,
    ConversationParticipantRecord,
)
from kass_enricher.one_liners import (
    ConversationIntentDetail,
    ConversationOneLinerInput,
    OpenAIOneLinerGenerator,
    clean_summary_text,
    extract_message_dates,
    fetch_conversations_for_one_liners,
    resolve_recipient,
)
from kass_enricher.one_liners_cli import render_records, sort_records
from kass_enricher.openai_client import OpenAIConfig
from kass_enricher.postgres_repository import PostgresEnrichmentRepository


class OneLinersTestCase(unittest.TestCase):
    def test_resolve_recipient_excludes_owner_and_builds_linkedin_url(self) -> None:
        ctx = ConversationContext(
            conversation_id="conv-1",
            project_id="ZackKass_LinkedIn",
            platform_id="linkedin",
            subject="Maya Lin",
            revision=1,
            updated_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
            participants=[
                ConversationParticipantRecord(
                    identity_id="id-zack",
                    display_name="Zack Kass",
                    vanity_name="zackkass",
                    profile_url="https://www.linkedin.com/in/zackkass",
                ),
                ConversationParticipantRecord(
                    identity_id="id-maya",
                    display_name="Maya Lin",
                    vanity_name="maya-lin",
                    profile_url=None,
                ),
            ],
        )
        item = ConversationOneLinerInput(
            ctx=ctx,
            account_identity_ids={"id-zack"},
        )
        name, url = resolve_recipient(item)
        self.assertEqual(name, "Maya Lin")
        self.assertEqual(url, "https://www.linkedin.com/in/maya-lin")

    def test_openai_one_liner_generation_and_formats(self) -> None:
        t0 = datetime(2026, 10, 10, 15, 30, tzinfo=timezone.utc)
        t1 = datetime(2026, 10, 14, 9, 0, tzinfo=timezone.utc)
        now_ref = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)

        ctx = ConversationContext(
            conversation_id="conv-keynote-1",
            project_id="ZackKass_LinkedIn",
            platform_id="linkedin",
            subject="Elena Rostova",
            revision=2,
            updated_at=t1,
            participants=[
                ConversationParticipantRecord(
                    identity_id="id-elena",
                    display_name="Elena Rostova",
                    vanity_name="elena-rostova",
                    profile_url="https://www.linkedin.com/in/elena-rostova/?utm_source=share",
                )
            ],
            messages=[
                ConversationMessageRecord(
                    id="m-1",
                    author_identity_id="id-elena",
                    author_display_name="Elena Rostova",
                    content="Hi Zack, are you available to keynote Global AI Summit?",
                    created_at=t0,
                    updated_at=t0,
                ),
                ConversationMessageRecord(
                    id="m-2",
                    author_identity_id="id-elena",
                    author_display_name="Elena Rostova",
                    content="Following up on speaker fees and October dates.",
                    created_at=t1,
                    updated_at=t1,
                ),
            ],
        )
        item = ConversationOneLinerInput(
            ctx=ctx,
            intent_ids=("speaking_request",),
            intent_names=("Speaking request",),
            event_names=("Global AI Summit",),
            is_spam=False,
        )

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/v1/chat/completions")
            body = json.loads(request.content.decode("utf-8"))
            self.assertIn("Speaking request", body["messages"][1]["content"])
            self.assertIn("2026-10-10", body["messages"][1]["content"])
            self.assertIn("2026-10-14", body["messages"][1]["content"])
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "summary": "Keynote speaker inquiry for Global AI Summit with fee follow-up left unanswered.",
                                        "stale_with_open_agenda": True,
                                        "open_agenda_note": "Awaiting speaker fee and date confirmation",
                                    }
                                )
                            }
                        }
                    ]
                },
            )

        client = httpx.Client(transport=httpx.MockTransport(handler))
        gen = OpenAIOneLinerGenerator(
            OpenAIConfig(api_key="sk-test", model="gpt-4o-mini"),
            client=client,
            stale_days=14,
        )
        record = gen.generate_one_liner(item, use_openai=True, now_utc=now_ref)
        self.assertNotIn("\n", record.one_liner)
        self.assertIn("Elena Rostova", record.one_liner)
        self.assertIn("https://www.linkedin.com/in/elena-rostova", record.one_liner)
        self.assertIn("Speaking request", record.one_liner)
        self.assertIn("2026-10-10", record.one_liner)
        self.assertIn("2026-10-14", record.one_liner)
        self.assertIn("Stale Open Agenda: Yes", record.one_liner)
        self.assertTrue(record.stale_with_open_agenda)

        # Verify Markdown report, JSON, and CSV render cleanly
        md_text = render_records(sort_records([record], "stale"), "markdown")
        self.assertIn("# LinkedIn Conversation Executive Report", md_text)
        self.assertIn("**Stale with open agenda:** 1", md_text)
        self.assertIn("https://www.linkedin.com/in/elena-rostova", md_text)

        parsed_json = json.loads(render_records([record], "json"))
        self.assertEqual(parsed_json[0]["recipient_name"], "Elena Rostova")
        csv_text = render_records([record], "csv")
        rows = list(csv.DictReader(io.StringIO(csv_text)))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["stale_with_open_agenda"], "true")

    def test_extract_dates_recovers_historical_from_relative_timestamp_and_strips_filler(self) -> None:
        ingest_today = datetime(2026, 12, 11, 17, 15, tzinfo=timezone.utc)
        ctx = ConversationContext(
            conversation_id="conv-hist",
            project_id="ZackKass_LinkedIn",
            platform_id="linkedin",
            subject="Alex Rivera",
            revision=1,
            updated_at=ingest_today,
            messages=[
                ConversationMessageRecord(
                    id="m-old",
                    content="Loved your talk in Vegas!",
                    created_at=ingest_today,
                    relative_timestamp="May 21 9:10 AM",
                ),
                ConversationMessageRecord(
                    id="m-newer",
                    content="Let's schedule a podcast?",
                    created_at=ingest_today,
                    relative_timestamp="Nov 18 2:30 PM",
                ),
            ],
        )
        initial, latest, days = extract_message_dates(ctx, now_utc=ingest_today)
        self.assertEqual(initial, "2026-05-21")
        self.assertEqual(latest, "2026-11-18")
        self.assertEqual(days, 23)

        self.assertEqual(
            clean_summary_text("Conversation initiated with Alex Rivera: Invited Zack to podcast."),
            "Invited Zack to podcast.",
        )

    def test_fetch_conversations_sql_filters_and_dates(self) -> None:
        class _Cur:
            def __init__(self, queries: list[tuple[str, object]]) -> None:
                self._queries = queries
                self._rows: list[dict] = []

            def __enter__(self):
                return self

            def __exit__(self, *args) -> None:
                return None

            def execute(self, sql: str, params=None) -> None:
                self._queries.append((sql, params))
                self._rows = []

            def fetchall(self) -> list[dict]:
                return self._rows

            def fetchone(self):
                return None

        class _Conn:
            def __init__(self) -> None:
                self.queries: list[tuple[str, object]] = []

            def cursor(self):
                return _Cur(self.queries)

            def commit(self) -> None:
                return None

            def rollback(self) -> None:
                return None

            def close(self) -> None:
                return None

        conn = _Conn()
        repo = PostgresEnrichmentRepository(
            "postgresql://kass:kass@localhost:5432/kass_crm",
            connect_fn=lambda _dsn: conn,
        )
        res = fetch_conversations_for_one_liners(
            repo, project_id="ZackKass_LinkedIn", exclude_spam=True, limit=0
        )
        self.assertEqual(res, [])
        sql, params = conn.queries[0]
        self.assertIn("c.project_id = %s", sql)
        self.assertIn("COALESCE(ca.is_spam, FALSE) = FALSE", sql)
        self.assertNotIn("LIMIT", sql)
        self.assertEqual(params, ["ZackKass_LinkedIn"])

        initial, latest, days = extract_message_dates(
            ConversationContext(
                conversation_id="c-empty",
                project_id="Default",
                platform_id="linkedin",
                subject="Empty",
                revision=1,
                updated_at=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
            ),
            now_utc=datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc),
        )
        self.assertEqual((initial, latest, days), ("2026-12-01", "2026-12-01", 10))

    def test_includes_intent_values_taxonomy_descriptions_and_llm_descriptions(self) -> None:
        t0 = datetime(2026, 11, 20, 14, 0, tzinfo=timezone.utc)
        now_ref = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)

        class _IntentFetchCursor:
            def __init__(self) -> None:
                self._rows: list[dict] = []

            def __enter__(self):
                return self

            def __exit__(self, *args) -> None:
                return None

            def execute(self, sql: str, params=None) -> None:
                if "FROM canonical.conversations c" in sql:
                    self._rows = [
                        {"id": "conv-intent-1", "is_spam": False, "spam_reason": None}
                    ]
                elif "FROM canonical.platform_connections" in sql:
                    self._rows = []
                elif "FROM enrichment.conversation_intents ci" in sql:
                    self._rows = [
                        {
                            "conversation_id": "conv-intent-1",
                            "intent_id": "other_review.ambiguous",
                            "intent_name": "Unclear intent",
                            "intent_description": "The sender's purpose cannot be determined from the message.",
                            "llm_description": "Sender wants to follow up on an unspecified Tuesday call.",
                            "evidence": "circle back about Tuesday",
                            "confidence": 0.72,
                            "assignment_source": "ai",
                        }
                    ]
                elif "FROM enrichment.conversation_events" in sql:
                    self._rows = []
                elif "FROM canonical.conversations" in sql and "WHERE id = %s" in sql:
                    self._rows = [
                        {
                            "id": "conv-intent-1",
                            "project_id": "ZackKass_LinkedIn",
                            "platform_id": "linkedin",
                            "subject": "Jordan Cho",
                            "revision": 1,
                            "updated_at": t0,
                        }
                    ]
                elif "FROM canonical.conversation_participants" in sql:
                    self._rows = [
                        {
                            "identity_id": "id-jordan",
                            "person_id": None,
                            "display_name": "Jordan Cho",
                            "vanity_name": "jordan-cho",
                            "profile_url": "https://www.linkedin.com/in/jordan-cho",
                            "identity_type": "person",
                        }
                    ]
                elif "FROM canonical.messages m" in sql:
                    self._rows = [
                        {
                            "id": "msg-1",
                            "content": "Let's circle back about Tuesday!",
                            "author_identity_id": "id-jordan",
                            "author_display_name": "Jordan Cho",
                            "author_vanity_name": "jordan-cho",
                            "author_profile_url": "https://www.linkedin.com/in/jordan-cho",
                            "author_identity_type": "person",
                            "relative_timestamp": "Nov 20",
                            "created_at": t0,
                            "updated_at": t0,
                        }
                    ]
                else:
                    self._rows = []

            def fetchall(self) -> list[dict]:
                return list(self._rows)

            def fetchone(self):
                return self._rows[0] if self._rows else None

        class _IntentFetchConn:
            def cursor(self):
                return _IntentFetchCursor()

            def commit(self) -> None:
                return None

            def rollback(self) -> None:
                return None

            def close(self) -> None:
                return None

        repo = PostgresEnrichmentRepository(
            "postgresql://kass:kass@localhost:5432/kass_crm",
            connect_fn=lambda _dsn: _IntentFetchConn(),
        )
        items = fetch_conversations_for_one_liners(repo)
        self.assertEqual(len(items), 1)
        self.assertEqual(len(items[0].intents), 1)
        self.assertEqual(items[0].intents[0].intent_id, "other_review.ambiguous")
        self.assertEqual(
            items[0].intents[0].llm_description,
            "Sender wants to follow up on an unspecified Tuesday call.",
        )

        gen = OpenAIOneLinerGenerator(OpenAIConfig(api_key="", model="gpt-4o-mini"), stale_days=14)
        rec = gen.generate_one_liner(items[0], use_openai=False, now_utc=now_ref)
        self.assertIn("other_review.ambiguous", rec.one_liner)
        self.assertIn("Unclear intent", rec.one_liner)
        self.assertIn("The sender's purpose cannot be determined from the message.", rec.one_liner)
        self.assertIn("LLM: Sender wants to follow up on an unspecified Tuesday call.", rec.one_liner)

        parsed = json.loads(render_records([rec], "json"))
        self.assertEqual(parsed[0]["intent_ids"], ["other_review.ambiguous"])
        self.assertEqual(
            parsed[0]["intent_descriptions"],
            ["The sender's purpose cannot be determined from the message."],
        )
        self.assertEqual(
            parsed[0]["intent_llm_descriptions"],
            ["Sender wants to follow up on an unspecified Tuesday call."],
        )
        self.assertEqual(parsed[0]["intents"][0]["evidence"], "circle back about Tuesday")

        csv_rows = list(csv.DictReader(io.StringIO(render_records([rec], "csv"))))
        self.assertEqual(csv_rows[0]["intent_ids"], "other_review.ambiguous")
        self.assertEqual(csv_rows[0]["intents"], "Unclear intent")
        self.assertEqual(
            csv_rows[0]["intent_descriptions"],
            "The sender's purpose cannot be determined from the message.",
        )
        self.assertEqual(
            csv_rows[0]["intent_llm_descriptions"],
            "Sender wants to follow up on an unspecified Tuesday call.",
        )

    def test_excludes_secondary_owner_by_person_id_and_emits_provenance_and_action_state(self) -> None:
        t0 = datetime(2026, 4, 3, 14, 2, tzinfo=timezone.utc)
        t1 = datetime(2026, 4, 10, 16, 0, tzinfo=timezone.utc)
        ctx = ConversationContext(
            conversation_id="conv-zack-split",
            project_id="ZackKass_LinkedIn",
            platform_id="linkedin",
            subject="Diogo Silva",
            revision=1,
            updated_at=t1,
            participants=[
                ConversationParticipantRecord(
                    identity_id="67c3346f-secondary-zack",
                    person_id="person-zack-unified",
                    display_name="Zack Kass",
                    profile_url="https://www.linkedin.com/in/ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY",
                ),
                ConversationParticipantRecord(
                    identity_id="id-diogo",
                    person_id="person-diogo",
                    display_name="Diogo Silva",
                    vanity_name="diogo-silva",
                    profile_url="https://www.linkedin.com/in/diogo-silva",
                ),
            ],
            messages=[
                ConversationMessageRecord(
                    id="msg-init",
                    author_identity_id="67c3346f-secondary-zack",
                    author_display_name="Zack Kass",
                    author_profile_url="https://www.linkedin.com/in/ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY",
                    content="Congrats on the launch Diogo!",
                    created_at=t0,
                    updated_at=t0,
                ),
                ConversationMessageRecord(
                    id="msg-last",
                    author_identity_id="67c3346f-secondary-zack",
                    author_display_name="Zack Kass",
                    author_profile_url="https://www.linkedin.com/in/ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY",
                    content="Let me know once you have the schedule.",
                    created_at=t1,
                    updated_at=t1,
                ),
            ],
            owner_identity_ids=frozenset({"552ffc30-conn-zack", "67c3346f-secondary-zack"}),
        )
        item = ConversationOneLinerInput(
            ctx=ctx,
            account_identity_ids={"552ffc30-conn-zack"},
            account_person_ids={"person-zack-unified"},
            account_handles={"https://www.linkedin.com/in/zackkass"},
            account_names={"zack kass"},
            thread_external_id="9020480d-9f0d-4492-a0f6-c06456057029",
            thread_external_namespace="linkedin:thread",
            intent_ids=("fan_mail.congratulations",),
            intent_names=("Congratulations",),
            action_owner="correspondent",
            action_status="awaiting_their_reply",
            action_summary="Waiting for Diogo to send schedule.",
            action_evidence_message_id="msg-last",
            last_message_direction="outbound",
        )
        gen = OpenAIOneLinerGenerator(OpenAIConfig(api_key="", model="gpt-4o-mini"), stale_days=14)
        rec = gen.generate_one_liner(
            item,
            use_openai=False,
            now_utc=datetime(2026, 12, 12, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(rec.recipient_name, "Diogo Silva")
        self.assertEqual(rec.recipient_person_id, "person-diogo")
        self.assertEqual(rec.thread_external_id, "9020480d-9f0d-4492-a0f6-c06456057029")
        self.assertEqual(rec.initial_message_id, "msg-init")
        self.assertEqual(rec.latest_message_id, "msg-last")
        # Correspondent owes reply, so owner does NOT have a stale open agenda item.
        self.assertEqual(rec.action_owner, "correspondent")
        self.assertEqual(rec.action_status, "awaiting_their_reply")
        self.assertFalse(rec.stale_with_open_agenda)
        self.assertIn("Ref: conv=conv-zack-split thread=9020480d-9f0d-4492-a0f6-c06456057029 msgs=msg-init..msg-last", rec.one_liner)

    def test_migration_default_action_state_does_not_mask_unenriched_threads(self) -> None:
        t0 = datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc)
        now_ref = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
        ctx = ConversationContext(
            conversation_id="conv-mig-default",
            project_id="ZackKass_LinkedIn",
            platform_id="linkedin",
            subject="Alex Rivera",
            revision=1,
            updated_at=t0,
            participants=[
                ConversationParticipantRecord(
                    identity_id="id-alex",
                    display_name="Alex Rivera",
                )
            ],
            messages=[
                ConversationMessageRecord(
                    id="m-1",
                    author_identity_id="id-alex",
                    author_display_name="Alex Rivera",
                    content="Can we confirm your speaking fee for June?",
                    created_at=t0,
                    updated_at=t0,
                )
            ],
        )
        # Simulates pre-Phase-3 migration default: action_owner='none', action_status='no_action',
        # last_message_direction=None, action_assignment_source='rule', action_confidence=None.
        default_row_item = ConversationOneLinerInput(
            ctx=ctx,
            account_identity_ids={"id-zack"},
            intent_ids=("engagement_coordination.fee_negotiation",),
            intent_names=("Fees and negotiation",),
            action_owner="none",
            action_status="no_action",
            action_summary=None,
            last_message_direction=None,
            action_assignment_source="rule",
            action_confidence=None,
        )
        gen = OpenAIOneLinerGenerator(OpenAIConfig(api_key="", model="gpt-4o-mini"), stale_days=14)
        fallback_rec = gen.generate_one_liner(default_row_item, use_openai=False, now_utc=now_ref)
        self.assertTrue(fallback_rec.stale_with_open_agenda)
        self.assertEqual(fallback_rec.action_owner, "owner")
        self.assertEqual(fallback_rec.action_status, "awaiting_our_reply")

        # Once Phase 3 enriches action_owner='correspondent', last_message_direction='outbound',
        # OpenAIOneLinerGenerator uses persisted DB action state and passes it in user_prompt.
        captured_prompts: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            captured_prompts.append(payload["messages"][1]["content"])
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "summary": "Awaiting Alex's email confirmation.",
                                        "stale_with_open_agenda": True,
                                        "open_agenda_note": "Ignored when persisted",
                                    }
                                )
                            }
                        }
                    ]
                },
            )

        client = httpx.Client(transport=httpx.MockTransport(handler))
        ai_gen = OpenAIOneLinerGenerator(
            OpenAIConfig(api_key="sk-test", model="gpt-6-luna"),
            client=client,
            stale_days=14,
        )
        enriched_item = ConversationOneLinerInput(
            ctx=ctx,
            account_identity_ids={"id-zack"},
            intent_ids=("engagement_coordination.fee_negotiation",),
            intent_names=("Fees and negotiation",),
            action_owner="correspondent",
            action_status="awaiting_their_reply",
            action_summary="Waiting for Alex to send agenda details.",
            last_message_direction="outbound",
            action_assignment_source="ai",
            action_confidence=0.9,
        )
        ai_rec = ai_gen.generate_one_liner(enriched_item, use_openai=True, now_utc=now_ref)
        self.assertFalse(ai_rec.stale_with_open_agenda)
        self.assertEqual(ai_rec.action_owner, "correspondent")
        self.assertEqual(ai_rec.action_status, "awaiting_their_reply")
        self.assertIn("Persisted Action State: owner=correspondent, status=awaiting_their_reply", captured_prompts[0])


if __name__ == "__main__":
    unittest.main()
