from __future__ import annotations

from kass_canonical import Person
from kass_contracts import AssignmentSource, EnrichmentChange
from kass_enricher.models import UnresolvedIdentity
from kass_enricher.repository import EnrichmentRepository


PERSON_RESOLVER_VERSION = "person-resolver-v1"


class PersonResolver:
    """Resolves platform identities (`identity_type = 'person'`) to canonical.people records."""

    def resolve(
        self,
        repository: EnrichmentRepository,
        identity: UnresolvedIdentity,
    ) -> tuple[Person, EnrichmentChange | None]:
        return repository.resolve_identity_to_person(
            identity,
            source=AssignmentSource.RULE,
            model_or_rule_version=PERSON_RESOLVER_VERSION,
        )
