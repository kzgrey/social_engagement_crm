from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from kass_contracts import ChangeOperation, PublishingStatus
from kass_publisher import InMemoryPublishingStore, PublisherService
from kass_publisher.destinations.monday import (
    MondayApiError,
    MondayReadOnlyClient,
    load_env_token,
    parse_column_labels,
)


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

    def test_monday_client_enforces_read_only_and_parses_boards_and_labels(self) -> None:
        calls: list[dict] = []

        def fake_transport(url, headers, payload, timeout):
            calls.append({"url": url, "headers": headers, "payload": payload})
            if "items_page" in payload["query"]:
                return {
                    "data": {
                        "boards": [
                            {
                                "id": "9901",
                                "name": "Speaking Pipeline",
                                "state": "active",
                                "board_kind": "public",
                                "items_count": 2,
                                "workspace": {"id": "ws-1", "name": "Zack Kass"},
                                "groups": [{"id": "topics", "title": "Inbound", "color": "#579bfc"}],
                                "columns": [
                                    {
                                        "id": "status",
                                        "title": "Intent",
                                        "type": "status",
                                        "settings_str": '{"labels":{"0":"Speaking","1":"Advisory"}}',
                                    }
                                ],
                                "items_page": {
                                    "cursor": None,
                                    "items": [
                                        {
                                            "id": "item-1",
                                            "name": "FinTech Mexico",
                                            "created_at": "2026-12-01T00:00:00Z",
                                            "group": {"id": "topics", "title": "Inbound"},
                                            "column_values": [
                                                {"id": "status", "type": "status", "text": "Speaking", "value": "{}"}
                                            ],
                                        }
                                    ],
                                },
                            }
                        ]
                    }
                }
            return {
                "data": {
                    "me": {
                        "id": "u-1",
                        "name": "Kevin Grey",
                        "email": "kevin@example.com",
                        "account": {"id": "a-1", "name": "Kass", "slug": "kass"},
                    },
                    "workspaces": [{"id": "ws-1", "name": "Zack Kass", "kind": "open", "description": ""}],
                    "boards": [
                        {
                            "id": "9901",
                            "name": "Speaking Pipeline",
                            "state": "active",
                            "board_kind": "public",
                            "items_count": 2,
                            "workspace": {"id": "ws-1", "name": "Zack Kass"},
                            "groups": [],
                            "columns": [
                                {
                                    "id": "status",
                                    "title": "Intent",
                                    "type": "status",
                                    "settings_str": '{"labels":{"0":"Speaking","1":"Advisory"}}',
                                }
                            ],
                        }
                    ],
                }
            }

        client = MondayReadOnlyClient(api_token="tok-test-123", transport_fn=fake_transport)

        with self.assertRaises(ValueError):
            client.query("mutation { create_item(board_id: 1, item_name: \"x\") { id } }")

        overview = client.fetch_overview()
        self.assertEqual(overview["me"]["account"]["slug"], "kass")
        self.assertEqual(overview["boards"][0]["columns"][0]["labels"], ["Speaking", "Advisory"])
        self.assertEqual(calls[0]["headers"]["Authorization"], "tok-test-123")

        board = client.inspect_board("9901", item_limit=5)
        self.assertEqual(board["name"], "Speaking Pipeline")
        self.assertEqual(board["items_page"]["items"][0]["name"], "FinTech Mexico")
        self.assertEqual(parse_column_labels('{"labels":[{"name":"Partner"}]}'), ["Partner"])

    def test_monday_client_surfaces_graphql_errors_and_loads_env(self) -> None:
        def error_transport(_url, _headers, _payload, _timeout):
            return {"errors": [{"message": "Not Authenticated"}]}

        client = MondayReadOnlyClient(api_token="bad-token", transport_fn=error_transport)
        with self.assertRaises(MondayApiError):
            client.fetch_overview()

        with tempfile.TemporaryDirectory() as tmpdir:
            env_file = Path(tmpdir) / ".env"
            env_file.write_text('MONDAY_API_TOKEN="env-secret-token"\nMONDAY_API_VERSION="2025-10"\n', encoding="utf-8")
            tok, ver = load_env_token([env_file])
            self.assertEqual(tok, "env-secret-token")
            self.assertEqual(ver, "2025-10")


if __name__ == "__main__":
    unittest.main()
