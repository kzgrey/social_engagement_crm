from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from kass_canonical import Intent
from kass_contracts import AssignmentSource
from kass_enricher.audit import (
    ConversationAuditSnapshot,
    OpenAIConversationAuditor,
    apply_audit_correction,
    detect_deterministic_findings,
    load_audit_targets,
    parse_audit_targets_text,
)
from kass_enricher.audit_cli import render_audit_reports
from kass_enricher.models import (
    DEFAULT_INTENTS,
    ConversationContext,
    ConversationMessageRecord,
    ConversationParticipantRecord,
)
from kass_enricher.one_liners import ConversationIntentDetail
from kass_enricher.openai_client import OpenAIConfig, clear_openai_model_caches
from kass_enricher.postgres_repository import PostgresEnrichmentRepository


class AuditTestCase(unittest.TestCase):
    def test_parse_markdown_table_json_and_issue_overrides(self) -> None:
        md = """
| Conversation ID (`conv`) | Suspected issue |
|---|---|
| `1fbe1856-e902-4018-91f2-5abd1045be3a` | Possible reversal of action ownership |
| `b5364953-2466-4941-b798-9cc33dd87863` | Possible reversal of investment direction |
| `883eb5c5-dd16-4343-b8b8-56e8c066c767` | Verify source type and participant identity |
"""
        parsed = parse_audit_targets_text(md)
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[0].conversation_id, "1fbe1856-e902-4018-91f2-5abd1045be3a")
        self.assertEqual(parsed[0].suspected_issue, "Possible reversal of action ownership")
        self.assertEqual(parsed[2].conversation_id, "883eb5c5-dd16-4343-b8b8-56e8c066c767")

        from_cli = load_audit_targets(
            conversation_ids=["1fbe1856-e902-4018-91f2-5abd1045be3a"],
            issue_overrides=["1fbe1856-e902-4018-91f2-5abd1045be3a=Reversed owner"],
        )
        self.assertEqual(len(from_cli), 1)
        self.assertEqual(from_cli[0].suspected_issue, "Reversed owner")

    def test_deterministic_checks_catch_no_action_contradiction_and_source_type(self) -> None:
        t0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
        snap = ConversationAuditSnapshot(
            ctx=ConversationContext(
                conversation_id="46a3c557-b610-4d1c-bde0-9492df107276",
                project_id="ZackKass_LinkedIn",
                platform_id="linkedin",
                subject="Jane Doe",
                revision=1,
                updated_at=t0,
                messages=[
                    ConversationMessageRecord(
                        id="m-post",
                        content="Congrats on the talk!",
                        created_at=t0,
                        updated_at=t0,
                    )
                ],
            ),
            thread_external_namespace="linkedin:post",
            thread_external_id="urn:li:share:12345",
            message_types=("comment",),
            action_owner="none",
            action_status="no_action",
            action_summary="Send speaker bio next week.",
        )
        findings = detect_deterministic_findings(snap)
        cats = {f.category for f in findings}
        self.assertIn("no_action_contradiction", cats)
        self.assertIn("source_type", cats)
        self.assertIn("participant_identity", cats)

    def test_openai_auditor_reports_demonstrable_error_preserves_valid_and_applies_human_fix(self) -> None:
        clear_openai_model_caches()
        t0 = datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc)
        t1 = datetime(2026, 5, 2, 11, 0, tzinfo=timezone.utc)

        snap_error = ConversationAuditSnapshot(
            ctx=ConversationContext(
                conversation_id="1fbe1856-e902-4018-91f2-5abd1045be3a",
                project_id="ZackKass_LinkedIn",
                platform_id="linkedin",
                subject="Morgan Lee",
                revision=1,
                updated_at=t1,
                participants=[
                    ConversationParticipantRecord(
                        identity_id="id-zack",
                        person_id="p-zack",
                        display_name="Zack Kass",
                    ),
                    ConversationParticipantRecord(
                        identity_id="id-morgan",
                        person_id="p-morgan",
                        display_name="Morgan Lee",
                        profile_url="https://www.linkedin.com/in/morgan-lee",
                    ),
                ],
                messages=[
                    ConversationMessageRecord(
                        id="msg-0",
                        author_identity_id="id-morgan",
                        author_display_name="Morgan Lee",
                        content="Can we explore hosting you in October?",
                        created_at=t0,
                        updated_at=t0,
                    ),
                    ConversationMessageRecord(
                        id="msg-1",
                        author_identity_id="id-zack",
                        author_display_name="Zack Kass",
                        content="Sure, please email my team your dates and budget so we can review.",
                        created_at=t1,
                        updated_at=t1,
                    ),
                ],
                owner_identity_ids=frozenset({"id-zack"}),
            ),
            thread_external_namespace="linkedin:thread",
            thread_external_id="thread-morgan",
            message_types=("direct_message",),
            participants_detail=(
                {
                    "identity_id": "id-morgan",
                    "person_id": "p-morgan",
                    "person_name": "Morgan Lee",
                    "display_name": "Morgan Lee",
                    "profile_url": "https://www.linkedin.com/in/morgan-lee",
                    "identity_type": "person",
                    "is_owner": False,
                },
            ),
            account_identity_ids=frozenset({"id-zack"}),
            account_person_ids=frozenset({"p-zack"}),
            action_owner="owner",
            action_status="awaiting_our_reply",
            action_summary="Zack needs to send dates and budget.",
            action_evidence_message_id="msg-1",
            last_message_direction="outbound",
            intents=(
                ConversationIntentDetail(
                    intent_id="speaking_request.conference",
                    name="Conference appearance",
                    evidence="hosting you in October",
                    assignment_source="ai",
                ),
            ),
            suspected_issue="Possible reversal of action ownership",
        )

        snap_valid = ConversationAuditSnapshot(
            ctx=ConversationContext(
                conversation_id="b5364953-2466-4941-b798-9cc33dd87863",
                project_id="ZackKass_LinkedIn",
                platform_id="linkedin",
                subject="Priya Nair",
                revision=1,
                updated_at=t0,
                participants=[
                    ConversationParticipantRecord(
                        identity_id="id-priya",
                        person_id="p-priya",
                        display_name="Priya Nair",
                        profile_url="https://www.linkedin.com/in/priya-nair",
                    )
                ],
                messages=[
                    ConversationMessageRecord(
                        id="msg-inv-0",
                        author_identity_id="id-priya",
                        author_display_name="Priya Nair",
                        content="Our fund would love to invest $250k in your new AI startup if you are raising.",
                        created_at=t0,
                        updated_at=t0,
                    )
                ],
            ),
            thread_external_namespace="linkedin:thread",
            thread_external_id="thread-priya",
            message_types=("direct_message",),
            account_identity_ids=frozenset({"id-zack"}),
            action_owner="owner",
            action_status="awaiting_our_reply",
            action_summary="Decide whether to take investor intro.",
            last_message_direction="inbound",
            intents=(
                ConversationIntentDetail(
                    intent_id="business_opportunity.investment_proposal",
                    name="Funding offer",
                    evidence="invest $250k in your new AI startup",
                    assignment_source="ai",
                ),
            ),
            suspected_issue="Possible reversal of investment direction",
        )

        captured_payloads: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode("utf-8"))
            captured_payloads.append(payload)
            self.assertNotIn("temperature", payload)
            prompt_text = payload["messages"][1]["content"]
            if "1fbe1856-e902-4018-91f2-5abd1045be3a" in prompt_text:
                resp = {
                    "verdict": "demonstrable_error",
                    "specific_issue": "Ownership was reversed: in msg-1 Zack asked Morgan to email dates and budget, so Morgan (correspondent) owes the next step.",
                    "findings": [
                        {
                            "category": "action_ownership",
                            "severity": "high",
                            "verdict": "confirmed_error",
                            "summary": "Stored owner='owner' contradicts msg-1 where Zack asked Morgan to send dates and budget.",
                            "evidence_message_indices": [1],
                            "evidence_quotes": ["please email my team your dates and budget"],
                        }
                    ],
                    "proposed_correction": {
                        "action_owner": "correspondent",
                        "action_status": "awaiting_their_reply",
                        "action_summary": "Awaiting Morgan Lee to email dates and budget.",
                        "clear_action_summary": False,
                        "evidence_message_index": 1,
                        "add_intent_ids": [],
                        "remove_intent_ids": [],
                        "is_spam": None,
                        "rationale": "Zack's reply (msg-1) handed the next step to correspondent.",
                    },
                }
            else:
                resp = {
                    "verdict": "preserved_supported",
                    "specific_issue": "Existing investment_proposal intent is directly supported by msg-inv-0 offering to invest in Zack's startup.",
                    "findings": [
                        {
                            "category": "intent_direction",
                            "severity": "none",
                            "verdict": "supported_as_is",
                            "summary": "Priya offered to invest in Zack's startup, matching investment_proposal.",
                            "evidence_message_indices": [0],
                            "evidence_quotes": ["invest $250k in your new AI startup"],
                        }
                    ],
                    "proposed_correction": {
                        "action_owner": None,
                        "action_status": None,
                        "action_summary": None,
                        "clear_action_summary": False,
                        "evidence_message_index": None,
                        "add_intent_ids": [],
                        "remove_intent_ids": [],
                        "is_spam": None,
                        "rationale": None,
                    },
                }
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(resp)}}]})

        intents = [
            Intent(id=iid, name=iname, description=idesc, enabled=True)
            for iid, iname, idesc in DEFAULT_INTENTS
        ]
        client = httpx.Client(transport=httpx.MockTransport(handler))
        auditor = OpenAIConversationAuditor(
            OpenAIConfig(api_key="sk-test", model="gpt-6-luna"),
            client=client,
        )
        reports = auditor.audit_many(
            [snap_error, snap_valid],
            allowed_intents=intents,
            workers=1,
        )
        self.assertEqual(len(reports), 2)
        self.assertEqual(reports[0].verdict, "demonstrable_error")
        self.assertEqual(reports[0].findings[0].evidence_message_ids, ("msg-1",))
        self.assertEqual(reports[0].proposed_correction.action_owner, "correspondent")
        self.assertEqual(reports[0].proposed_correction.action_status, "awaiting_their_reply")
        self.assertEqual(reports[0].proposed_correction.action_evidence_message_id, "msg-1")

        self.assertEqual(reports[1].verdict, "preserved_supported")
        self.assertFalse(reports[1].proposed_correction.has_changes)

        rendered_md = render_audit_reports(reports, "markdown")
        self.assertIn("demonstrable_error", rendered_md)
        self.assertIn("preserved_supported", rendered_md)

        # Verify apply_audit_correction updates DB only on demonstrable_error and preserves valid record
        recorded: list[tuple[str, object]] = []

        class _ApplyCursor:
            def __init__(self) -> None:
                self.rowcount = 1
                self._rows: list[dict] = []

            def __enter__(self):
                return self

            def __exit__(self, *args) -> None:
                return None

            def execute(self, sql: str, params=None) -> None:
                recorded.append((sql, params))
                if "FROM enrichment.conversation_assessments" in sql:
                    self._rows = [
                        {
                            "action_owner": "owner",
                            "action_status": "awaiting_our_reply",
                            "action_summary": "Zack needs to send dates and budget.",
                            "action_evidence_message_id": "msg-1",
                            "last_message_direction": "outbound",
                            "action_assignment_source": "ai",
                        }
                    ]
                elif "COALESCE(MAX(revision), 0)" in sql:
                    self._rows = [{"max_rev": 1}]
                else:
                    self._rows = []

            def fetchone(self):
                return self._rows[0] if self._rows else None

        class _ApplyConn:
            def cursor(self):
                return _ApplyCursor()

            def commit(self) -> None:
                return None

            def rollback(self) -> None:
                return None

            def close(self) -> None:
                return None

        pg_repo = PostgresEnrichmentRepository(
            "postgresql://kass:kass@localhost:5432/kass_crm",
            connect_fn=lambda _dsn: _ApplyConn(),
        )
        self.assertTrue(
            apply_audit_correction(pg_repo, snap_error, reports[0], source=AssignmentSource.HUMAN)
        )
        self.assertFalse(
            apply_audit_correction(pg_repo, snap_valid, reports[1], source=AssignmentSource.HUMAN)
        )
        upsert_call = next(p for s, p in recorded if "INSERT INTO enrichment.conversation_assessments" in s)
        self.assertIn("correspondent", upsert_call)
        self.assertIn("awaiting_their_reply", upsert_call)
        self.assertIn("human", upsert_call)

    def test_audit_cli_main_reprocess_and_apply_fixes_end_to_end(self) -> None:
        from kass_enricher import audit_cli

        t0 = datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc)
        cid = "1fbe1856-e902-4018-91f2-5abd1045be3a"
        snap = ConversationAuditSnapshot(
            ctx=ConversationContext(
                conversation_id=cid,
                project_id="ZackKass_LinkedIn",
                platform_id="linkedin",
                subject="Morgan Lee",
                revision=1,
                updated_at=t0,
                messages=[
                    ConversationMessageRecord(
                        id="msg-0",
                        author_identity_id="id-zack",
                        author_display_name="Zack Kass",
                        content="Please send over your dates.",
                        created_at=t0,
                        updated_at=t0,
                    )
                ],
                owner_identity_ids=frozenset({"id-zack"}),
            ),
            action_owner="owner",
            action_status="awaiting_our_reply",
            action_summary="Zack owes dates.",
            suspected_issue="Possible reversal of action ownership",
        )
        intents = [
            Intent(id=iid, name=iname, description=idesc, enabled=True)
            for iid, iname, idesc in DEFAULT_INTENTS
        ]
        reproc_calls: list[str] = []
        apply_calls: list[str] = []

        class _FakeRepo:
            def __init__(self, _dsn: str) -> None:
                pass

            def ensure_schema(self) -> None:
                return None

            def list_enabled_intents(self):
                return intents

        class _FakeEnricher:
            openai_analyzer = None

            def enrich_conversation(self, ctx, *, enabled_intents=None):
                reproc_calls.append(ctx.conversation_id)
                return []

        class _FakeAuditor:
            def __init__(self, _cfg) -> None:
                pass

            def close(self) -> None:
                return None

            def audit_many(self, snapshots, *, allowed_intents, use_openai=True, workers=4):
                from kass_enricher.audit import AuditCorrectionProposal, ConversationAuditReport

                return [
                    ConversationAuditReport(
                        conversation_id=snapshots[0].ctx.conversation_id,
                        project_id="ZackKass_LinkedIn",
                        subject="Morgan Lee",
                        source_namespace="linkedin:thread",
                        thread_external_id="t-1",
                        message_types=("direct_message",),
                        recipient_name="Morgan Lee",
                        recipient_profile_url="https://www.linkedin.com/in/morgan-lee",
                        suspected_issue=snapshots[0].suspected_issue,
                        verdict="demonstrable_error",
                        specific_issue="Zack asked Morgan for dates.",
                        findings=(),
                        proposed_correction=AuditCorrectionProposal(
                            action_owner="correspondent",
                            action_status="awaiting_their_reply",
                            action_summary="Awaiting Morgan Lee dates.",
                            rationale="Outbound ask.",
                        ),
                        current_analysis={},
                        model_used="gpt-6-luna",
                    )
                ]

        with tempfile.TemporaryDirectory() as tmpdir:
            in_path = Path(tmpdir) / "suspects.md"
            out_path = Path(tmpdir) / "report.md"
            in_path.write_text(f"| `{cid}` | Possible reversal of action ownership |\n", encoding="utf-8")

            with (
                patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test", "OPENAI_MODEL": "gpt-6-luna"}),
                patch.object(audit_cli, "PostgresEnrichmentRepository", _FakeRepo),
                patch.object(audit_cli, "fetch_audit_snapshots", return_value=([snap], [])),
                patch.object(audit_cli.EnricherService, "from_env", return_value=_FakeEnricher()),
                patch.object(audit_cli, "OpenAIConversationAuditor", _FakeAuditor),
                patch.object(
                    audit_cli,
                    "apply_audit_correction",
                    side_effect=lambda _r, _s, rep, **_kw: (apply_calls.append(rep.conversation_id) or True),
                ),
            ):
                rc = audit_cli.main(
                    [
                        "--input-file",
                        str(in_path),
                        "--reprocess",
                        "--apply-fixes",
                        "--format",
                        "markdown",
                        "--output",
                        str(out_path),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(reproc_calls, [cid])
            self.assertEqual(apply_calls, [cid])
            md_text = out_path.read_text(encoding="utf-8")
            self.assertIn("demonstrable_error", md_text)
            self.assertIn(cid, md_text)


if __name__ == "__main__":
    unittest.main()
