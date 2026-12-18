from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import logging
from typing import Any, Optional

from kass_canonical import PublishingReference
from kass_contracts import ChangeOperation, PublishingResult, PublishingStatus
from kass_publisher.destinations.monday.config import (
    DEFAULT_MONDAY_CONNECTION_ID,
    MondayBoardMapping,
)
from kass_publisher.destinations.monday.write_client import MondayWriteClient
from kass_publisher.people_publisher import PeoplePublisher, execute_board_sync
from kass_publisher.postgres_repository import PostgresPublishingRepository, PublishEntityPayload


logger = logging.getLogger(__name__)


def _format_update_timestamp(raw_ts: Any) -> str:
    text = str(raw_ts or "").strip()
    if not text:
        return "unknown time"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        dt = parsed if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M UTC")
    except ValueError:
        return text


def format_message_update_body(update: dict[str, Any]) -> str:
    """Format a canonical message dict into an idempotent Monday Item Update body."""
    ts_label = _format_update_timestamp(update.get("timestamp"))
    author = (str(update.get("author_name") or "").strip() or "Unknown")[:120]
    content = str(update.get("content") or "").strip() or "(no text content)"
    body = f"[{ts_label}] {author}:\n{content}"
    return body[:65000]


class ConversationPublisher:
    """Milestone 3 publisher for Conversations (DMs), Participants relations, and Message Updates."""

    def __init__(
        self,
        *,
        repo: PostgresPublishingRepository,
        client: MondayWriteClient,
        conversations_mapping: MondayBoardMapping,
        people_mapping: Optional[MondayBoardMapping] = None,
        destination_connection_id: str = DEFAULT_MONDAY_CONNECTION_ID,
        group_id: str = "",
    ) -> None:
        if not conversations_mapping.board_id.strip():
            raise ValueError("Conversations board mapping requires a non-empty board_id.")
        self.repo = repo
        self.client = client
        self.conversations_mapping = conversations_mapping
        self.people_mapping = people_mapping
        self.destination_connection_id = destination_connection_id
        self.group_id = group_id

    def _lookup_person_or_org_external_id(self, entity_id: str) -> Optional[str]:
        for entity_type in ("Person", "OrganizationIdentity"):
            ref = self.repo.get_reference(
                self.destination_connection_id, entity_type, entity_id
            )
            if ref is not None and ref.destination_external_id:
                return ref.destination_external_id
        return None

    def _ensure_participants_published(self, snapshots: list[PublishEntityPayload]) -> dict[str, str]:
        """Resolve all referenced People/Orgs to Monday item IDs, auto-publishing missing ones first."""
        unique_refs: list[str] = list(
            dict.fromkeys(
                str(ref_id).strip()
                for snap in snapshots
                for ref_id in (snap.fields.get("participant_refs") or [])
                if str(ref_id or "").strip()
            )
        )
        if not unique_refs:
            return {}

        resolved: dict[str, str] = {}
        missing: list[str] = []
        for ref_id in unique_refs:
            ext_id = self._lookup_person_or_org_external_id(ref_id)
            if ext_id:
                resolved[ref_id] = ext_id
            else:
                missing.append(ref_id)

        if missing and self.people_mapping is not None and self.people_mapping.board_id.strip():
            logger.info(
                "Auto-publishing %d unreferenced participant(s) to People board %s before Conversations sync.",
                len(missing),
                self.people_mapping.board_id,
            )
            PeoplePublisher(
                repo=self.repo,
                client=self.client,
                mapping=self.people_mapping,
                destination_connection_id=self.destination_connection_id,
            ).sync(limit=0, entity_ids=missing)
            for ref_id in missing:
                ext_id = self._lookup_person_or_org_external_id(ref_id)
                if ext_id:
                    resolved[ref_id] = ext_id
        elif missing:
            logger.warning(
                "Cannot auto-publish %d missing participant(s): People board mapping is not configured.",
                len(missing),
            )
        return resolved

    def sync(
        self,
        *,
        limit: int = 25,
        entity_id: Optional[str] = None,
        force: bool = False,
        published_only: bool = False,
    ) -> dict[str, Any]:
        started_at = datetime.now(timezone.utc)
        if published_only and not entity_id:
            known_ids = self.repo.list_published_entity_ids(
                destination_connection_id=self.destination_connection_id,
                entity_types=("Conversation",),
            )
            snapshots = self.repo.fetch_conversation_snapshots(limit=limit, entity_ids=known_ids)
        else:
            snapshots = self.repo.fetch_conversation_snapshots(limit=limit, entity_id=entity_id)

        resolved_people = self._ensure_participants_published(snapshots)
        extra_fields: dict[tuple[str, str], dict[str, Any]] = {}
        for snap in snapshots:
            rel_ids = list(
                dict.fromkeys(
                    resolved_people[str(ref_id)]
                    for ref_id in (snap.fields.get("participant_refs") or [])
                    if str(ref_id) in resolved_people
                )
            )
            if rel_ids:
                extra_fields[(snap.entity_type, snap.entity_id)] = {"participants": rel_ids}

        updates_created = 0
        updates_skipped = 0
        updates_failed = 0
        update_errors: list[str] = []

        def _sync_updates_for_item(snap: PublishEntityPayload, monday_item_id: str) -> None:
            nonlocal updates_created, updates_skipped, updates_failed
            for upd in snap.updates:
                msg_id = str(upd.get("message_id") or "").strip()
                if not msg_id:
                    continue
                existing = self.repo.get_reference(
                    self.destination_connection_id, "MessageUpdate", msg_id
                )
                if existing is not None:
                    updates_skipped += 1
                    continue

                body = format_message_update_body(upd)
                msg_hash = hashlib.sha256(f"{msg_id}:{body}".encode("utf-8")).hexdigest()
                try:
                    update_id = self.client.create_update(item_id=monday_item_id, body=body)
                    self.repo.save_reference(
                        PublishingReference(
                            destination_connection_id=self.destination_connection_id,
                            entity_type="MessageUpdate",
                            entity_id=msg_id,
                            destination_object_type="update",
                            destination_scope=f"board:{self.conversations_mapping.board_id}/item:{monday_item_id}",
                            destination_external_id=update_id,
                            last_published_revision=1,
                            payload_sha256=msg_hash,
                        )
                    )
                    self.repo.record_result(
                        PublishingResult(
                            destination_connection_id=self.destination_connection_id,
                            entity_type="MessageUpdate",
                            entity_id=msg_id,
                            published_revision=1,
                            operation=ChangeOperation.CREATE,
                            status=PublishingStatus.SUCCEEDED,
                            destination_external_id=update_id,
                        )
                    )
                    updates_created += 1
                except Exception as exc:
                    updates_failed += 1
                    update_errors.append(f"MessageUpdate:{msg_id}: {exc}")
                    self.repo.record_result(
                        PublishingResult(
                            destination_connection_id=self.destination_connection_id,
                            entity_type="MessageUpdate",
                            entity_id=msg_id,
                            published_revision=1,
                            operation=ChangeOperation.CREATE,
                            status=PublishingStatus.FAILED,
                            destination_external_id=None,
                            failure_reason=str(exc),
                        )
                    )

        def _summary_extras() -> tuple[dict[str, Any], list[str], bool]:
            return (
                {
                    "updatesCreated": updates_created,
                    "updatesSkipped": updates_skipped,
                    "updatesFailed": updates_failed,
                },
                update_errors,
                updates_failed == 0,
            )

        return execute_board_sync(
            repo=self.repo,
            client=self.client,
            board_id=self.conversations_mapping.board_id,
            snapshots=snapshots,
            destination_connection_id=self.destination_connection_id,
            stage="conversations",
            canonical_id_column_id=self.conversations_mapping.canonical_id_column_id,
            group_id=self.group_id,
            mapping=self.conversations_mapping,
            force=force,
            started_at=started_at,
            extra_fields=extra_fields,
            on_item_ready=_sync_updates_for_item,
            summary_extras_fn=_summary_extras,
        )
