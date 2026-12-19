from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from kass_publisher.conversation_publisher import make_message_update_hooks
from kass_publisher.destinations.monday.config import (
    DEFAULT_MONDAY_CONNECTION_ID,
    MondayBoardMapping,
)
from kass_publisher.destinations.monday.write_client import MondayWriteClient
from kass_publisher.people_publisher import ensure_people_refs_published, execute_board_sync
from kass_publisher.postgres_repository import PostgresPublishingRepository


class PostPublisher:
    """Milestone 4 publisher for Social Posts (feed_post), separated relations, and Post/Comment Updates."""

    def __init__(
        self,
        *,
        repo: PostgresPublishingRepository,
        client: MondayWriteClient,
        posts_mapping: MondayBoardMapping,
        people_mapping: Optional[MondayBoardMapping] = None,
        destination_connection_id: str = DEFAULT_MONDAY_CONNECTION_ID,
        group_id: str = "",
    ) -> None:
        if not posts_mapping.board_id.strip():
            raise ValueError("Social Posts board mapping requires a non-empty board_id.")
        self.repo = repo
        self.client = client
        self.posts_mapping = posts_mapping
        self.people_mapping = people_mapping
        self.destination_connection_id = destination_connection_id
        self.group_id = group_id

    def sync(
        self,
        *,
        limit: int = 25,
        entity_id: Optional[str] = None,
        entity_ids: Optional[list[str]] = None,
        force: bool = False,
        published_only: bool = False,
    ) -> dict[str, Any]:
        started_at = datetime.now(timezone.utc)
        if published_only and not entity_id and entity_ids is None:
            known_ids = self.repo.list_published_entity_ids(
                destination_connection_id=self.destination_connection_id,
                entity_types=("FeedPost",),
            )
            snapshots = self.repo.fetch_post_snapshots(limit=limit, entity_ids=known_ids)
        else:
            snapshots = self.repo.fetch_post_snapshots(
                limit=limit,
                entity_id=entity_id,
                entity_ids=entity_ids,
            )

        referenced_people: list[str] = []
        for snap in snapshots:
            author_ref = snap.fields.get("post_author_ref")
            if author_ref:
                referenced_people.append(str(author_ref))
            for c_ref in snap.fields.get("commenter_refs") or []:
                if c_ref:
                    referenced_people.append(str(c_ref))
            for m_ref in snap.fields.get("mentioned_entity_refs") or []:
                if m_ref:
                    referenced_people.append(str(m_ref))

        resolved_people = ensure_people_refs_published(
            repo=self.repo,
            client=self.client,
            people_mapping=self.people_mapping,
            destination_connection_id=self.destination_connection_id,
            ref_ids=referenced_people,
            caller_label="Social Posts sync",
        )

        extra_fields: dict[tuple[str, str], dict[str, Any]] = {}
        for snap in snapshots:
            row_extra: dict[str, Any] = {}
            author_ref = str(snap.fields.get("post_author_ref") or "").strip()
            if author_ref and author_ref in resolved_people:
                row_extra["post_author"] = [resolved_people[author_ref]]

            commenter_ids = list(
                dict.fromkeys(
                    resolved_people[str(ref_id)]
                    for ref_id in (snap.fields.get("commenter_refs") or [])
                    if str(ref_id) in resolved_people
                    and (not author_ref or str(ref_id) != author_ref)
                )
            )
            if commenter_ids:
                row_extra["commenters"] = commenter_ids

            mentioned_ids = list(
                dict.fromkeys(
                    resolved_people[str(ref_id)]
                    for ref_id in (snap.fields.get("mentioned_entity_refs") or [])
                    if str(ref_id) in resolved_people
                )
            )
            if mentioned_ids:
                row_extra["mentioned_entities"] = mentioned_ids

            if row_extra:
                extra_fields[(snap.entity_type, snap.entity_id)] = row_extra

        on_item_ready, summary_extras_fn = make_message_update_hooks(
            repo=self.repo,
            client=self.client,
            board_id=self.posts_mapping.board_id,
            destination_connection_id=self.destination_connection_id,
        )

        return execute_board_sync(
            repo=self.repo,
            client=self.client,
            board_id=self.posts_mapping.board_id,
            snapshots=snapshots,
            destination_connection_id=self.destination_connection_id,
            stage="posts",
            canonical_id_column_id=self.posts_mapping.canonical_id_column_id,
            group_id=self.group_id,
            mapping=self.posts_mapping,
            force=force,
            started_at=started_at,
            extra_fields=extra_fields,
            on_item_ready=on_item_ready,
            summary_extras_fn=summary_extras_fn,
        )
