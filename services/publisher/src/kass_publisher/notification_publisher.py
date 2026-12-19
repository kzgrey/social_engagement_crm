from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Optional

from kass_publisher.destinations.monday.config import (
    DEFAULT_MONDAY_CONNECTION_ID,
    MondayBoardMapping,
)
from kass_publisher.destinations.monday.write_client import MondayWriteClient
from kass_publisher.people_publisher import ensure_people_refs_published, execute_board_sync
from kass_publisher.post_publisher import PostPublisher
from kass_publisher.postgres_repository import PostgresPublishingRepository, PublishEntityPayload


logger = logging.getLogger(__name__)


class NotificationMentionPublisher:
    """Milestone 4 publisher for Mentions & Notifications with Actor, Mentioned Entity, and Source Post links."""

    def __init__(
        self,
        *,
        repo: PostgresPublishingRepository,
        client: MondayWriteClient,
        notifications_mapping: MondayBoardMapping,
        people_mapping: Optional[MondayBoardMapping] = None,
        posts_mapping: Optional[MondayBoardMapping] = None,
        destination_connection_id: str = DEFAULT_MONDAY_CONNECTION_ID,
        group_id: str = "",
        include_standalone_mentions: bool = True,
    ) -> None:
        if not notifications_mapping.board_id.strip():
            raise ValueError("Mentions & Notifications board mapping requires a non-empty board_id.")
        self.repo = repo
        self.client = client
        self.notifications_mapping = notifications_mapping
        self.people_mapping = people_mapping
        self.posts_mapping = posts_mapping
        self.destination_connection_id = destination_connection_id
        self.group_id = group_id
        self.include_standalone_mentions = include_standalone_mentions

    def _ensure_posts_published(self, snapshots: list[PublishEntityPayload]) -> dict[str, str]:
        post_ids = list(
            dict.fromkeys(
                str(snap.fields.get("source_post_id") or "").strip()
                for snap in snapshots
                if str(snap.fields.get("source_post_id") or "").strip()
            )
        )
        if not post_ids:
            return {}

        resolved: dict[str, str] = {}
        missing: list[str] = []
        for pid in post_ids:
            ref = self.repo.get_reference(self.destination_connection_id, "FeedPost", pid)
            if ref is not None and ref.destination_external_id:
                resolved[pid] = ref.destination_external_id
            else:
                missing.append(pid)

        if missing and self.posts_mapping is not None and self.posts_mapping.board_id.strip():
            logger.info(
                "Auto-publishing %d unreferenced Social Post(s) to board %s before Notifications sync.",
                len(missing),
                self.posts_mapping.board_id,
            )
            PostPublisher(
                repo=self.repo,
                client=self.client,
                posts_mapping=self.posts_mapping,
                people_mapping=self.people_mapping,
                destination_connection_id=self.destination_connection_id,
            ).sync(limit=0, entity_ids=missing)
            for pid in missing:
                ref = self.repo.get_reference(self.destination_connection_id, "FeedPost", pid)
                if ref is not None and ref.destination_external_id:
                    resolved[pid] = ref.destination_external_id
        elif missing:
            logger.warning(
                "Cannot auto-publish %d missing Social Post(s): Posts board mapping is not configured.",
                len(missing),
            )
        return resolved

    def _load_snapshots(
        self,
        *,
        limit: int,
        entity_id: Optional[str],
        published_only: bool,
    ) -> list[PublishEntityPayload]:
        if published_only and not entity_id:
            known_notif_ids = self.repo.list_published_entity_ids(
                destination_connection_id=self.destination_connection_id,
                entity_types=("Notification",),
            )
            snapshots = self.repo.fetch_notification_snapshots(
                limit=limit, entity_ids=known_notif_ids
            )
            if self.include_standalone_mentions and (limit <= 0 or len(snapshots) < limit):
                rem = 0 if limit <= 0 else max(0, limit - len(snapshots))
                if limit <= 0 or rem > 0:
                    known_mention_ids = self.repo.list_published_entity_ids(
                        destination_connection_id=self.destination_connection_id,
                        entity_types=("Mention",),
                    )
                    snapshots.extend(
                        self.repo.fetch_standalone_mention_snapshots(
                            limit=rem, entity_ids=known_mention_ids
                        )
                    )
            return snapshots

        snapshots = self.repo.fetch_notification_snapshots(limit=limit, entity_id=entity_id)
        if not self.include_standalone_mentions:
            return snapshots

        if entity_id:
            if not snapshots:
                snapshots = self.repo.fetch_standalone_mention_snapshots(
                    limit=limit, entity_id=entity_id
                )
            return snapshots

        if limit <= 0:
            snapshots.extend(self.repo.fetch_standalone_mention_snapshots(limit=0))
        elif len(snapshots) < limit:
            snapshots.extend(
                self.repo.fetch_standalone_mention_snapshots(limit=limit - len(snapshots))
            )
        return snapshots

    def sync(
        self,
        *,
        limit: int = 25,
        entity_id: Optional[str] = None,
        force: bool = False,
        published_only: bool = False,
    ) -> dict[str, Any]:
        started_at = datetime.now(timezone.utc)
        snapshots = self._load_snapshots(
            limit=limit, entity_id=entity_id, published_only=published_only
        )

        # Dependency order: Social Posts (which auto-publishes its own People) -> direct Actor/Mentioned People
        resolved_posts = self._ensure_posts_published(snapshots)

        referenced_people: list[str] = []
        for snap in snapshots:
            actor_ref = snap.fields.get("actor_ref")
            if actor_ref:
                referenced_people.append(str(actor_ref))
            for m_ref in snap.fields.get("mentioned_entity_refs") or []:
                if m_ref:
                    referenced_people.append(str(m_ref))

        resolved_people = ensure_people_refs_published(
            repo=self.repo,
            client=self.client,
            people_mapping=self.people_mapping,
            destination_connection_id=self.destination_connection_id,
            ref_ids=referenced_people,
            caller_label="Mentions & Notifications sync",
        )

        extra_fields: dict[tuple[str, str], dict[str, Any]] = {}
        for snap in snapshots:
            row_extra: dict[str, Any] = {}
            actor_ref = str(snap.fields.get("actor_ref") or "").strip()
            if actor_ref and actor_ref in resolved_people:
                row_extra["actor"] = [resolved_people[actor_ref]]

            mentioned_ids = list(
                dict.fromkeys(
                    resolved_people[str(ref_id)]
                    for ref_id in (snap.fields.get("mentioned_entity_refs") or [])
                    if str(ref_id) in resolved_people
                )
            )
            if mentioned_ids:
                row_extra["mentioned_entity"] = mentioned_ids

            source_post_id = str(snap.fields.get("source_post_id") or "").strip()
            if source_post_id and source_post_id in resolved_posts:
                row_extra["source_post"] = [resolved_posts[source_post_id]]

            if row_extra:
                extra_fields[(snap.entity_type, snap.entity_id)] = row_extra

        return execute_board_sync(
            repo=self.repo,
            client=self.client,
            board_id=self.notifications_mapping.board_id,
            snapshots=snapshots,
            destination_connection_id=self.destination_connection_id,
            stage="notifications",
            canonical_id_column_id=self.notifications_mapping.canonical_id_column_id,
            group_id=self.group_id,
            mapping=self.notifications_mapping,
            force=force,
            started_at=started_at,
            extra_fields=extra_fields,
        )
