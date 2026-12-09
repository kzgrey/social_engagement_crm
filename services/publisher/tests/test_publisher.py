from __future__ import annotations

import unittest

from kass_contracts import ChangeOperation, PublishingStatus
from kass_publisher import InMemoryPublishingStore, PublisherService


class FakeMondayAdapter:
    def __init__(self, fail_after_create: bool = False) -> None:
        self.records: dict[str, tuple[str, str, int]] = {}
        self.created_count = 0
        self.updated_count = 0
        self.fail_after_create = fail_after_create

    def find_existing_id(self, entity_type: str, entity_id: str) -> str | None:
        for ext_id, (e_type, e_id, _) in self.records.items():
            if e_type == entity_type and e_id == entity_id:
                return ext_id
        return None

    def create_record(self, entity_type: str, entity_id: str, revision: int) -> str:
        self.created_count += 1
        ext_id = f"monday-item-{self.created_count}"
        self.records[ext_id] = (entity_type, entity_id, revision)
        if self.fail_after_create:
            self.fail_after_create = False
            raise TimeoutError("Timed out reading response after remote create")
        return ext_id

    def update_record(
        self, external_id: str, entity_type: str, entity_id: str, revision: int
    ) -> None:
        self.updated_count += 1
        self.records[external_id] = (entity_type, entity_id, revision)


class PublisherTestCase(unittest.TestCase):
    def test_timeout_after_create_reconciles_without_duplicate(self) -> None:
        adapter = FakeMondayAdapter(fail_after_create=True)
        store = InMemoryPublishingStore()
        publisher = PublisherService(
            destination_connection_id="monday-main",
            destination_scope="board-1",
            adapter=adapter,
            store=store,
        )

        # First attempt creates remotely but times out before saving PublishingReference
        first = publisher.publish(entity_type="Conversation", entity_id="conv-1", revision=1)
        self.assertEqual(first.status, PublishingStatus.FAILED)
        self.assertEqual(adapter.created_count, 1)

        # Retry reconciles existing destination item and updates instead of creating a duplicate
        retry = publisher.publish(entity_type="Conversation", entity_id="conv-1", revision=1)
        self.assertEqual(retry.status, PublishingStatus.SUCCEEDED)
        self.assertEqual(retry.operation, ChangeOperation.UPDATE)
        self.assertEqual(retry.destination_external_id, "monday-item-1")
        self.assertEqual(adapter.created_count, 1)
        self.assertEqual(adapter.updated_count, 1)


if __name__ == "__main__":
    unittest.main()
