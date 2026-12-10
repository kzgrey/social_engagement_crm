from __future__ import annotations

import unittest

from kass_canonical import (
    Conversation,
    ConversationIntent,
    ExternalReference,
    Intent,
    Person,
    PlatformIdentity,
    PublishingReference,
    SyncCheckpoint,
)


class CanonicalModelTestCase(unittest.TestCase):
    def test_external_reference_uniqueness_key(self) -> None:
        ref = ExternalReference(
            entity_type="Message",
            entity_id="msg-1",
            platform_id="linkedin",
            external_type="urn:li:msg",
            external_namespace="global",
            external_id="12345",
        )
        self.assertEqual(ref.uniqueness_key(), ("Default", "linkedin", "urn:li:msg", "global", "12345"))

        ref_kevin = ExternalReference(
            entity_type="Message",
            entity_id="msg-2",
            platform_id="linkedin",
            external_type="urn:li:msg",
            external_namespace="global",
            external_id="12345",
            project_id="Kevin",
        )
        self.assertNotEqual(ref.uniqueness_key(), ref_kevin.uniqueness_key())

    def test_external_reference_requires_non_empty_namespace(self) -> None:
        with self.assertRaises(ValueError):
            ExternalReference(
                entity_type="Message",
                entity_id="msg-1",
                platform_id="linkedin",
                external_type="message_id",
                external_namespace="",
                external_id="12345",
            )

    def test_person_distinct_from_platform_identity_and_multi_intent(self) -> None:
        person = Person(name="Jane Doe")
        identity = PlatformIdentity(
            platform_id="linkedin",
            person_id=None,
            display_name="Jane Doe",
        )
        self.assertIsNone(identity.person_id)
        self.assertNotEqual(person.id, identity.id)

        conv = Conversation(platform_id="linkedin", subject="Keynote")
        intent_speaking = Intent(id="intent-speaking", name="Speaking request")
        intent_biz = Intent(id="intent-biz", name="Business opportunity")
        assignments = [
            ConversationIntent(
                conversation_id=conv.id,
                intent_id=intent_speaking.id,
                assignment_source="ai",
            ),
            ConversationIntent(
                conversation_id=conv.id,
                intent_id=intent_biz.id,
                assignment_source="human",
            ),
        ]
        self.assertEqual(len(assignments), 2)

    def test_checkpoint_and_publishing_reference(self) -> None:
        cp = SyncCheckpoint(
            platform_connection_id="conn-1",
            resource_type="conversation",
            scope_key="inbox",
            checkpoint_data={"cursor": "abc"},
        )
        pub_ref = PublishingReference(
            destination_connection_id="monday-1",
            entity_type="Conversation",
            entity_id="conv-1",
            destination_object_type="item",
            destination_scope="board-42",
            destination_external_id="item-99",
            last_published_revision=2,
        )
        self.assertEqual(cp.checkpoint_data["cursor"], "abc")
        self.assertEqual(pub_ref.last_published_revision, 2)


if __name__ == "__main__":
    unittest.main()
