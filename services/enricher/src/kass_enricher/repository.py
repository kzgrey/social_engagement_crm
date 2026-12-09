from __future__ import annotations

from kass_canonical import ConversationIntent, Intent
from kass_contracts import AssignmentSource, EnrichmentChange


class InMemoryEnrichmentRepository:
    """Stores derived ConversationIntent assignments separately from canonical source data."""

    def __init__(self) -> None:
        self.intents: dict[str, Intent] = {}
        self.conversation_intents: dict[str, list[ConversationIntent]] = {}
        self._revision_by_conv: dict[str, int] = {}

    def register_intent(self, intent: Intent) -> None:
        self.intents[intent.id] = intent

    def assign_intent(
        self,
        *,
        conversation_id: str,
        intent_id: str,
        source: AssignmentSource,
        input_revision: int,
        confidence: float | None = None,
        evidence: str | None = None,
        model_or_rule_version: str | None = None,
    ) -> EnrichmentChange | None:
        intent = self.intents.get(intent_id)
        if intent is None or not intent.enabled:
            raise ValueError(f"Intent '{intent_id}' is missing or disabled")

        existing = self.conversation_intents.setdefault(conversation_id, [])
        for current in existing:
            if current.intent_id == intent_id:
                # Never overwrite a human-confirmed assignment with automated reclassification
                if (
                    current.assignment_source == AssignmentSource.HUMAN.value
                    and source != AssignmentSource.HUMAN
                ):
                    return None
                if current.assignment_source == source.value and current.confidence == confidence:
                    return None
                current.assignment_source = source.value
                current.confidence = confidence
                current.evidence = evidence
                break
        else:
            existing.append(
                ConversationIntent(
                    conversation_id=conversation_id,
                    intent_id=intent_id,
                    assignment_source=source.value,
                    confidence=confidence,
                    evidence=evidence,
                )
            )

        rev = self._revision_by_conv.get(conversation_id, 0) + 1
        self._revision_by_conv[conversation_id] = rev
        return EnrichmentChange(
            entity_type="Conversation",
            entity_id=conversation_id,
            enrichment_type="intent",
            revision=rev,
            input_revision=input_revision,
            assignment_source=source,
            confidence=confidence,
            model_or_rule_version=model_or_rule_version,
            evidence=evidence,
        )
