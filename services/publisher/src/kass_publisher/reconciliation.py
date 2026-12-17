from __future__ import annotations

from typing import Optional, Protocol

from kass_canonical import PublishingReference
from kass_contracts import ChangeOperation, PublishingResult, PublishingStatus


class DestinationAdapter(Protocol):
    def find_existing_id(self, entity_type: str, entity_id: str) -> str | None: ...

    def create_record(self, entity_type: str, entity_id: str, revision: int) -> str: ...

    def update_record(
        self, external_id: str, entity_type: str, entity_id: str, revision: int
    ) -> None: ...


class PublishingStore(Protocol):
    def get_reference(
        self, destination_connection_id: str, entity_type: str, entity_id: str
    ) -> PublishingReference | None: ...

    def save_reference(self, ref: PublishingReference) -> None: ...

    def record_result(self, result: PublishingResult) -> None: ...


class InMemoryPublishingStore:
    def __init__(self) -> None:
        self.references: dict[tuple[str, str, str], PublishingReference] = {}
        self.results: list[PublishingResult] = []

    def get_reference(
        self, destination_connection_id: str, entity_type: str, entity_id: str
    ) -> PublishingReference | None:
        return self.references.get((destination_connection_id, entity_type, entity_id))

    def save_reference(self, ref: PublishingReference) -> None:
        key = (ref.destination_connection_id, ref.entity_type, ref.entity_id)
        self.references[key] = ref

    def record_result(self, result: PublishingResult) -> None:
        self.results.append(result)


class PublisherService:
    """Publishes canonical/enriched records idempotently using PublishingReference reconciliation."""

    def __init__(
        self,
        *,
        destination_connection_id: str,
        destination_scope: str,
        adapter: DestinationAdapter,
        store: PublishingStore,
    ) -> None:
        self.destination_connection_id = destination_connection_id
        self.destination_scope = destination_scope
        self.adapter = adapter
        self.store = store

    def publish(
        self,
        *,
        entity_type: str,
        entity_id: str,
        revision: int,
        destination_object_type: str = "item",
        payload_sha256: Optional[str] = None,
    ) -> PublishingResult:
        existing_ref = self.store.get_reference(
            self.destination_connection_id, entity_type, entity_id
        )

        # Reconcile uncertain prior creates before attempting another create
        if existing_ref is None:
            reconciled_id = self.adapter.find_existing_id(entity_type, entity_id)
            if reconciled_id is not None:
                existing_ref = PublishingReference(
                    destination_connection_id=self.destination_connection_id,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    destination_object_type=destination_object_type,
                    destination_scope=self.destination_scope,
                    destination_external_id=reconciled_id,
                    last_published_revision=0,
                    payload_sha256=None,
                )
                self.store.save_reference(existing_ref)

        operation = ChangeOperation.CREATE if existing_ref is None else ChangeOperation.UPDATE
        external_id = existing_ref.destination_external_id if existing_ref else None

        try:
            if existing_ref is None:
                external_id = self.adapter.create_record(entity_type, entity_id, revision)
            else:
                unchanged_hash = (
                    payload_sha256 is not None
                    and existing_ref.payload_sha256 is not None
                    and existing_ref.payload_sha256 == payload_sha256
                )
                if existing_ref.last_published_revision >= revision and (
                    payload_sha256 is None or unchanged_hash or existing_ref.payload_sha256 is None
                ):
                    result = PublishingResult(
                        destination_connection_id=self.destination_connection_id,
                        entity_type=entity_type,
                        entity_id=entity_id,
                        published_revision=revision,
                        operation=ChangeOperation.UPDATE,
                        status=PublishingStatus.SUCCEEDED,
                        destination_external_id=existing_ref.destination_external_id,
                    )
                    self.store.record_result(result)
                    return result
                self.adapter.update_record(
                    existing_ref.destination_external_id, entity_type, entity_id, revision
                )

            assert external_id is not None
            next_revision = (
                max(revision, existing_ref.last_published_revision + 1)
                if (existing_ref is not None and payload_sha256 is not None and existing_ref.payload_sha256 != payload_sha256)
                else revision
            )
            self.store.save_reference(
                PublishingReference(
                    destination_connection_id=self.destination_connection_id,
                    entity_type=entity_type,
                    entity_id=entity_id,
                    destination_object_type=destination_object_type,
                    destination_scope=self.destination_scope,
                    destination_external_id=external_id,
                    last_published_revision=next_revision,
                    payload_sha256=payload_sha256,
                )
            )
            result = PublishingResult(
                destination_connection_id=self.destination_connection_id,
                entity_type=entity_type,
                entity_id=entity_id,
                published_revision=next_revision,
                operation=operation,
                status=PublishingStatus.SUCCEEDED,
                destination_external_id=external_id,
            )
            self.store.record_result(result)
            return result
        except Exception as exc:
            result = PublishingResult(
                destination_connection_id=self.destination_connection_id,
                entity_type=entity_type,
                entity_id=entity_id,
                published_revision=revision,
                operation=operation,
                status=PublishingStatus.FAILED,
                destination_external_id=external_id,
                failure_reason=str(exc),
            )
            self.store.record_result(result)
            return result
