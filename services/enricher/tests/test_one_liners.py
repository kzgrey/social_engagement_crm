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


if __name__ == "__main__":
    unittest.main()
