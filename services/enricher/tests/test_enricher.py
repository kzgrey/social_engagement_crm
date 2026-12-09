from __future__ import annotations

import unittest

from kass_canonical import Intent
from kass_contracts import AssignmentSource
from kass_enricher import EnricherService, InMemoryEnrichmentRepository


class EnricherTestCase(unittest.TestCase):
    def test_multi_intent_and_human_override_protection(self) -> None:
        repo = InMemoryEnrichmentRepository()
        repo.register_intent(Intent(id="intent-speaking", name="Speaking request"))
        repo.register_intent(Intent(id="intent-biz", name="Business opportunity"))
        service = EnricherService(repo)

        # Human confirms speaking request
        human_changes = service.record_intent_classifications(
            conversation_id="conv-1",
            input_revision=1,
            intent_ids=["intent-speaking"],
            source=AssignmentSource.HUMAN,
        )
        self.assertEqual(len(human_changes), 1)

        # AI attempts to update same intent AND add a new pivoted intent
        ai_changes = service.record_intent_classifications(
            conversation_id="conv-1",
            input_revision=2,
            intent_ids=["intent-speaking", "intent-biz"],
            source=AssignmentSource.AI,
            confidence=0.88,
            model_or_rule_version="intent-v1",
        )
        # Only the new intent is emitted; human assignment is preserved
        self.assertEqual(len(ai_changes), 1)
        assignments = repo.conversation_intents["conv-1"]
        self.assertEqual(len(assignments), 2)
        self.assertEqual(assignments[0].assignment_source, "human")
        self.assertEqual(assignments[1].intent_id, "intent-biz")

    def test_rejects_retired_or_unknown_intent(self) -> None:
        repo = InMemoryEnrichmentRepository()
        repo.register_intent(Intent(id="intent-retired", name="Old", enabled=False))
        service = EnricherService(repo)

        with self.assertRaises(ValueError):
            service.record_intent_classifications(
                conversation_id="conv-1",
                input_revision=1,
                intent_ids=["intent-retired"],
                source=AssignmentSource.AI,
            )


if __name__ == "__main__":
    unittest.main()
