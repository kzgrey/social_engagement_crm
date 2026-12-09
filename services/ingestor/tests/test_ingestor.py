from __future__ import annotations

import unittest

from kass_contracts import ChangeOperation, RawCapture
from kass_ingestor import IngestorService, InMemoryCanonicalRepository


class IngestorTestCase(unittest.TestCase):
    def _sample_capture(self, content: str = "Would love to book Zack for a keynote.") -> RawCapture:
        return RawCapture(
            capture_id="cap-1",
            platform_id="linkedin",
            platform_connection_id="conn-zack",
            resource_type="conversation",
            payload_format="normalized-dom-json",
            payload_version="1.0",
            payload={
                "conversations": [
                    {
                        "externalId": "thread-101",
                        "namespace": "linkedin:global",
                        "subject": "Keynote inquiry",
                        "messages": [
                            {
                                "externalId": "msg-501",
                                "namespace": "linkedin:thread:thread-101",
                                "authorExternalId": "member-42",
                                "authorDisplayName": "Alex Rivera",
                                "content": content,
                            }
                        ],
                    }
                ]
            },
        )

    def test_idempotent_replay_and_edit_update(self) -> None:
        repo = InMemoryCanonicalRepository()
        service = IngestorService(repo)

        first = service.ingest(self._sample_capture())
        self.assertFalse(first.quarantined)
        self.assertEqual(len(first.changes), 2)
        self.assertEqual(first.changes[0].operation, ChangeOperation.CREATE)
        self.assertEqual(len(repo.conversations), 1)
        self.assertEqual(len(repo.messages), 1)
        self.assertEqual(len(repo.identities), 1)

        # Replay identical capture: no duplicate records and no new CanonicalChange
        replay = service.ingest(self._sample_capture())
        self.assertEqual(len(replay.changes), 0)
        self.assertEqual(len(repo.conversations), 1)
        self.assertEqual(len(repo.messages), 1)

        # Source message edit: updates same canonical entity and increments revision
        edited = service.ingest(self._sample_capture("Updated: keynote in Q2 2027?"))
        self.assertEqual(len(edited.changes), 1)
        self.assertEqual(edited.changes[0].operation, ChangeOperation.UPDATE)
        self.assertEqual(edited.changes[0].revision, 2)
        self.assertEqual(len(repo.messages), 1)

    def test_malformed_or_unsupported_capture_is_quarantined(self) -> None:
        repo = InMemoryCanonicalRepository()
        service = IngestorService(repo)

        bad_platform = RawCapture(
            capture_id="cap-unknown",
            platform_id="tiktok",
            platform_connection_id="conn-1",
            resource_type="comment",
            payload_format="json",
            payload_version="1.0",
            payload={},
        )
        res = service.ingest(bad_platform)
        self.assertTrue(res.quarantined)
        self.assertEqual(len(repo.quarantined_captures), 1)


if __name__ == "__main__":
    unittest.main()
