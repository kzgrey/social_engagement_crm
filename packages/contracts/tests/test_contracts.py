from __future__ import annotations

import json
import unittest

from kass_contracts import (
    AssignmentSource,
    CanonicalChange,
    ChangeOperation,
    EnrichmentChange,
    PublishingResult,
    PublishingStatus,
    RawCapture,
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


if __name__ == "__main__":
    unittest.main()
