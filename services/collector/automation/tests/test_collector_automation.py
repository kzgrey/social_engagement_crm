from __future__ import annotations

import unittest

from kass_canonical import SyncCheckpoint
from kass_collector_automation.checkpoint import InMemoryCheckpointStore, emit_with_checkpoint
from kass_contracts import RawCapture


class CollectorAutomationTestCase(unittest.TestCase):
    def test_checkpoint_advances_only_after_durable_ack(self) -> None:
        store = InMemoryCheckpointStore()
        capture = RawCapture(
            platform_id="linkedin",
            platform_connection_id="conn-zack",
            resource_type="conversation",
            payload_format="dom-html",
            payload_version="1.0",
            payload={"html": "<html></html>"},
        )
        checkpoint = SyncCheckpoint(
            platform_connection_id="conn-zack",
            resource_type="conversation",
            scope_key="inbox",
            checkpoint_data={"cursor": "msg-100"},
        )

        # Rejected delivery must NOT advance checkpoint
        self.assertFalse(
            emit_with_checkpoint(capture, checkpoint, lambda _: False, store)
        )
        self.assertIsNone(store.get("conn-zack", "conversation", "inbox"))

        # Accepted delivery advances checkpoint
        self.assertTrue(
            emit_with_checkpoint(capture, checkpoint, lambda _: True, store)
        )
        saved = store.get("conn-zack", "conversation", "inbox")
        self.assertIsNotNone(saved)
        assert saved is not None
        self.assertEqual(saved.checkpoint_data["cursor"], "msg-100")


if __name__ == "__main__":
    unittest.main()
