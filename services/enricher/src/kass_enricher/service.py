from __future__ import annotations

from kass_contracts import AssignmentSource, EnrichmentChange
from kass_enricher.repository import InMemoryEnrichmentRepository


class EnricherService:
    """Applies enrichment pipelines without mutating canonical source records."""

    def __init__(self, repository: InMemoryEnrichmentRepository) -> None:
        self.repository = repository

    def record_intent_classifications(
        self,
        *,
        conversation_id: str,
        input_revision: int,
        intent_ids: list[str],
        source: AssignmentSource,
        confidence: float | None = None,
        evidence: str | None = None,
        model_or_rule_version: str | None = None,
    ) -> list[EnrichmentChange]:
        """Associate one or more valid intentions without deleting prior conversation intentions."""
        emitted: list[EnrichmentChange] = []
        for intent_id in intent_ids:
            change = self.repository.assign_intent(
                conversation_id=conversation_id,
                intent_id=intent_id,
                source=source,
                input_revision=input_revision,
                confidence=confidence,
                evidence=evidence,
                model_or_rule_version=model_or_rule_version,
            )
            if change is not None:
                emitted.append(change)
        return emitted
