from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest

from kass_contracts import (
    AssignmentSource,
    CanonicalChange,
    ChangeOperation,
    EnrichmentChange,
    PublishingResult,
    PublishingStatus,
    RawCapture,
    best_person_display_name,
    canonicalize_linkedin_thread_id,
    load_repo_env,
    normalize_linkedin_profile_url,
    parse_relative_timestamp,
    sanitize_display_name,
)


class ContractsTestCase(unittest.TestCase):
    def test_raw_capture_camel_case_roundtrip(self) -> None:
        capture = RawCapture.from_dict(
            {
                "captureId": "cap-123",
                "platformId": "linkedin",
                "platformConnectionId": "conn-zack",
                "resourceType": "conversation",
                "capturedAt": "2026-12-08T18:00:00Z",
                "payloadFormat": "dom-html",
                "payloadVersion": "1.0",
                "payload": {"html": "<html></html>", "url": "https://www.linkedin.com/messaging/"},
            }
        )
        self.assertEqual(capture.capture_id, "cap-123")
        self.assertEqual(capture.platform_id, "linkedin")
        decoded = json.loads(capture.to_json())
        self.assertEqual(decoded["capture_id"], "cap-123")
        self.assertEqual(decoded["payload"]["url"], "https://www.linkedin.com/messaging/")

    def test_raw_capture_rejects_blank_required_fields(self) -> None:
        with self.assertRaises(ValueError):
            RawCapture(
                platform_id=" ",
                platform_connection_id="conn-1",
                resource_type="message",
                payload_format="json",
                payload_version="1.0",
                payload={},
            )

    def test_downstream_contract_envelopes(self) -> None:
        canonical = CanonicalChange(
            entity_type="Conversation",
            entity_id="conv-1",
            operation=ChangeOperation.CREATE,
            revision=1,
            capture_id="cap-123",
        )
        enrichment = EnrichmentChange(
            entity_type="Conversation",
            entity_id="conv-1",
            enrichment_type="intent",
            revision=1,
            input_revision=1,
            assignment_source=AssignmentSource.AI,
            confidence=0.92,
            model_or_rule_version="intent-v1",
        )
        publishing = PublishingResult(
            destination_connection_id="monday-main",
            entity_type="Conversation",
            entity_id="conv-1",
            published_revision=1,
            operation=ChangeOperation.CREATE,
            status=PublishingStatus.SUCCEEDED,
            destination_external_id="998877",
        )
        self.assertEqual(canonical.to_dict()["operation"], "create")
        self.assertEqual(enrichment.to_dict()["assignment_source"], "ai")
        self.assertEqual(publishing.to_dict()["status"], "succeeded")

    def test_load_repo_env_prefers_root_and_preserves_existing_environ(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / ".git").mkdir()
            (root / ".env").write_text(
                'OPENAI_API_KEY="sk-root"\nMONDAY_API_TOKEN=\'mon-root\'\nexport TEST_PORT="9001"\n',
                encoding="utf-8",
            )
            fallback = root / "legacy.env"
            fallback.write_text('OPENAI_API_KEY="sk-legacy"\nLEGACY_ONLY="yes"\n', encoding="utf-8")

            prev_port = os.environ.get("TEST_PORT")
            prev_key = os.environ.get("OPENAI_API_KEY")
            prev_mon = os.environ.get("MONDAY_API_TOKEN")
            prev_leg = os.environ.get("LEGACY_ONLY")
            try:
                os.environ["TEST_PORT"] = "7777"
                os.environ.pop("OPENAI_API_KEY", None)
                os.environ.pop("MONDAY_API_TOKEN", None)
                os.environ.pop("LEGACY_ONLY", None)

                loaded = load_repo_env(repo_root=root, fallback_paths=(fallback,))
                self.assertEqual(loaded, (root / ".env").resolve())
                self.assertEqual(os.environ.get("OPENAI_API_KEY"), "sk-root")
                self.assertEqual(os.environ.get("MONDAY_API_TOKEN"), "mon-root")
                self.assertEqual(os.environ.get("LEGACY_ONLY"), "yes")
                self.assertEqual(os.environ.get("TEST_PORT"), "7777")
            finally:
                for key, val in (
                    ("TEST_PORT", prev_port),
                    ("OPENAI_API_KEY", prev_key),
                    ("MONDAY_API_TOKEN", prev_mon),
                    ("LEGACY_ONLY", prev_leg),
                ):
                    if val is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = val

    def test_identity_url_sanitization_and_slug_humanization(self) -> None:
        self.assertIsNone(sanitize_display_name("https://www.linkedin.com/in/genoferraro"))
        self.assertEqual(sanitize_display_name("  Olivier   Attia "), "Olivier Attia")
        self.assertEqual(
            normalize_linkedin_profile_url(
                "https://www.linkedin.com/in/julia-b%C3%B6sch?utm_source=share&utm_medium=ios_app"
            ),
            "https://www.linkedin.com/in/julia-bösch",
        )
        samples = {
            "https://www.linkedin.com/in/lorin-reisner-06223a121?utm_source=share_via&utm_content=profile": "Lorin Reisner",
            "https://www.linkedin.com/in/olivier-attia/": "Olivier Attia",
            "https://www.linkedin.com/in/graham-oleson-a98a3824a/": "Graham Oleson",
            "https://www.linkedin.com/in/julia-b%C3%B6sch?utm_source=share": "Julia Bösch",
            "https://www.linkedin.com/in/genoferraro": "Genoferraro",
        }
        for raw_url, expected in samples.items():
            self.assertEqual(
                best_person_display_name(display_name=raw_url, profile_url=raw_url),
                expected,
            )

    def test_parse_relative_timestamp_variants_and_year_rollover(self) -> None:
        from datetime import datetime, timezone

        ref_dec = datetime(2026, 12, 11, 17, 0, tzinfo=timezone.utc)
        self.assertEqual(
            parse_relative_timestamp("Dec 9 10:15 AM", reference_dt=ref_dec).strftime("%Y-%m-%d"),
            "2026-12-09",
        )
        self.assertEqual(
            parse_relative_timestamp("Nov 18", reference_dt=ref_dec).strftime("%Y-%m-%d"),
            "2026-11-18",
        )
        self.assertEqual(
            parse_relative_timestamp("Feb 3, 2025 2:10 PM", reference_dt=ref_dec).strftime("%Y-%m-%d"),
            "2025-02-03",
        )
        self.assertEqual(
            parse_relative_timestamp("Yesterday 4:15 PM", reference_dt=ref_dec).strftime("%Y-%m-%d"),
            "2026-12-10",
        )
        ref_jan = datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(
            parse_relative_timestamp("Dec 9", reference_dt=ref_jan).strftime("%Y-%m-%d"),
            "2025-12-09",
        )

    def test_canonicalize_linkedin_thread_id(self) -> None:
        self.assertEqual(
            canonicalize_linkedin_thread_id("2-MDI4MTliODUtZTZjMi00MDJkLTg3NDItOWVlOWVmNWZhNmVkXzIwMA=="),
            "02819b85-e6c2-402d-8742-9ee9ef5fa6ed",
        )
        self.assertEqual(
            canonicalize_linkedin_thread_id("2-Njg5YmZiZWItYTI4Yi00YWE3LThmOWItODIzNTc2ZWYxYzBiXzEwMA%3D%3D"),
            "689bfbeb-a28b-4aa7-8f9b-823576ef1c0b",
        )
        self.assertEqual(
            canonicalize_linkedin_thread_id(
                "urn:li:msg_conversation:(urn:li:fsd_profile:ACoAAAP4n-kB-sh0lV6o9PjmU22e71wlPvIz-kY,2-MDI4MTliODUtZTZjMi00MDJkLTg3NDItOWVlOWVmNWZhNmVkXzIwMA==)"
            ),
            "02819b85-e6c2-402d-8742-9ee9ef5fa6ed",
        )
        self.assertEqual(
            canonicalize_linkedin_thread_id("02819B85-E6C2-402D-8742-9EE9EF5FA6ED"),
            "02819b85-e6c2-402d-8742-9ee9ef5fa6ed",
        )
        self.assertEqual(
            canonicalize_linkedin_thread_id("urn:li:msg_conversation:7788"),
            "urn:li:msg_conversation:7788",
        )
        self.assertIsNone(canonicalize_linkedin_thread_id("  "))


if __name__ == "__main__":
    unittest.main()
