from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from kass_canonical import PublishingReference
from kass_contracts import PublishingResult
from kass_publisher.destinations.monday.config import resolve_publish_project_id


def _default_connect(dsn: str) -> Any:
    import psycopg
    from psycopg.rows import dict_row

    return psycopg.connect(dsn, row_factory=dict_row)


def _find_schema_sql_files() -> list[Path]:
    here = Path(__file__).resolve()
    candidates = [
        here.parents[4] / "infra" / "db",
        here.parents[3] / "infra" / "db",
        Path("/app/infra/db"),
        Path.cwd() / "infra" / "db",
    ]
    for candidate in candidates:
        if candidate.is_dir():
            files = sorted(candidate.glob("*.sql"))
            if files:
                return files
    return []


def _json_safe(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _compute_payload_sha256(
    *,
    entity_type: str,
    entity_id: str,
    item_name: str,
    group_hint: str,
    fields: dict[str, Any],
    updates: tuple[dict[str, Any], ...],
) -> str:
    canonical_doc = {
        "entityType": entity_type,
        "entityId": entity_id,
        "itemName": item_name,
        "groupHint": group_hint,
        "fields": _json_safe(fields),
        "updates": _json_safe(updates),
    }
    raw = json.dumps(canonical_doc, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _conversation_group_hint(
    *,
    action_owner: Optional[str],
    action_status: Optional[str],
    is_spam: bool,
) -> str:
    if is_spam:
        return "Spam / Unsolicited"
    if action_owner in ("owner", "staff") and action_status == "awaiting_our_reply":
        return "Needs Our Reply"
    if action_status == "awaiting_their_reply":
        return "Awaiting Their Reply"
    if action_status == "scheduled":
        return "Scheduled"
    return "Completed / No Action"


@dataclass(frozen=True)
class PublishEntityPayload:
    """Single-project canonical/enriched record prepared for destination publishing (no project fields)."""

    entity_type: str
    entity_id: str
    item_name: str
    group_hint: str
    fields: dict[str, Any] = field(default_factory=dict)
    updates: tuple[dict[str, Any], ...] = ()
    payload_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.payload_sha256:
            digest = _compute_payload_sha256(
                entity_type=self.entity_type,
                entity_id=self.entity_id,
                item_name=self.item_name,
                group_hint=self.group_hint,
                fields=self.fields,
                updates=self.updates,
            )
            object.__setattr__(self, "payload_sha256", digest)

    def to_dict(self) -> dict[str, Any]:
        return _json_safe(asdict(self))


class PostgresPublishingRepository:
    """PostgreSQL store for single-project snapshot queries and publishing_references state."""

    def __init__(
        self,
        dsn: str,
        *,
        project_id: Optional[str] = None,
        connect_fn: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self.dsn = dsn.replace("postgresql+psycopg://", "postgresql://", 1)
        self.project_id = resolve_publish_project_id(project_id)
        self._connect_fn = connect_fn or _default_connect

    @contextmanager
    def _cursor(self, *, commit: bool = False) -> Iterator[Any]:
        conn = self._connect_fn(self.dsn)
        try:
            with conn.cursor() as cur:
                yield cur
            if commit:
                conn.commit()
        except Exception:
            if commit:
                conn.rollback()
            raise
        finally:
            conn.close()

    def ping(self) -> bool:
        with self._cursor() as cur:
            cur.execute("SELECT 1 AS ok")
            row = cur.fetchone()
            return bool(row and row.get("ok") == 1)

    @staticmethod
    def _table_exists(cur: Any, qualified_name: str) -> bool:
        cur.execute("SELECT to_regclass(%s) AS reg", (qualified_name,))
        row = cur.fetchone()
        return bool(row and row.get("reg"))

    def ensure_schema(self) -> None:
        with self._cursor(commit=True) as cur:
            has_runs = self._table_exists(cur, "publishing.publish_runs")
            has_attempts = self._table_exists(cur, "publishing.publish_attempts")
            has_refs = self._table_exists(cur, "publishing.publishing_references")
            if has_refs and has_runs and has_attempts:
                cur.execute(
                    """
                    SELECT 1 AS ok
                    FROM information_schema.columns
                    WHERE table_schema = 'publishing'
                      AND table_name = 'publishing_references'
                      AND column_name = 'payload_sha256'
                    """
                )
                if cur.fetchone() is not None:
                    return

            sql_files = _find_schema_sql_files()
            for sql_path in sql_files:
                cur.execute(sql_path.read_text(encoding="utf-8"))

    # ------------------------------------------------------------------
    # PublishingStore protocol implementation
    # ------------------------------------------------------------------

    def get_reference(
        self, destination_connection_id: str, entity_type: str, entity_id: str
    ) -> PublishingReference | None:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT destination_connection_id, entity_type, entity_id,
                       destination_object_type, destination_scope, destination_external_id,
                       last_published_revision, last_published_at, payload_sha256
                FROM publishing.publishing_references
                WHERE destination_connection_id = %s
                  AND entity_type = %s
                  AND entity_id = %s
                """,
                (destination_connection_id, entity_type, entity_id),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return PublishingReference(
                destination_connection_id=row["destination_connection_id"],
                entity_type=row["entity_type"],
                entity_id=row["entity_id"],
                destination_object_type=row["destination_object_type"],
                destination_scope=row["destination_scope"],
                destination_external_id=row["destination_external_id"],
                last_published_revision=int(row["last_published_revision"]),
                last_published_at=row["last_published_at"],
                payload_sha256=row.get("payload_sha256"),
            )

    def save_reference(self, ref: PublishingReference) -> None:
        with self._cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO publishing.publishing_references (
                    destination_connection_id, entity_type, entity_id,
                    destination_object_type, destination_scope, destination_external_id,
                    last_published_revision, last_published_at, payload_sha256
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (destination_connection_id, entity_type, entity_id)
                DO UPDATE SET
                    destination_object_type = EXCLUDED.destination_object_type,
                    destination_scope = EXCLUDED.destination_scope,
                    destination_external_id = EXCLUDED.destination_external_id,
                    last_published_revision = EXCLUDED.last_published_revision,
                    last_published_at = EXCLUDED.last_published_at,
                    payload_sha256 = EXCLUDED.payload_sha256
                """,
                (
                    ref.destination_connection_id,
                    ref.entity_type,
                    ref.entity_id,
                    ref.destination_object_type,
                    ref.destination_scope,
                    ref.destination_external_id,
                    ref.last_published_revision,
                    ref.last_published_at,
                    ref.payload_sha256,
                ),
            )

    def delete_reference(
        self, destination_connection_id: str, entity_type: str, entity_id: str
    ) -> int:
        with self._cursor(commit=True) as cur:
            cur.execute(
                """
                DELETE FROM publishing.publishing_references
                WHERE destination_connection_id = %s
                  AND entity_type = %s
                  AND entity_id = %s
                """,
                (destination_connection_id, entity_type, entity_id),
            )
            return int(cur.rowcount or 0)

    def record_result(self, result: PublishingResult) -> None:
        with self._cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO publishing.publish_attempts (
                    attempt_id, destination_connection_id, entity_type, entity_id,
                    published_revision, operation, status, destination_external_id,
                    failure_reason, attempted_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (attempt_id) DO NOTHING
                """,
                (
                    result.publishing_attempt_id,
                    result.destination_connection_id,
                    result.entity_type,
                    result.entity_id,
                    result.published_revision,
                    result.operation.value,
                    result.status.value,
                    result.destination_external_id,
                    result.failure_reason,
                    result.attempted_at,
                ),
            )

    def record_run(
        self,
        *,
        run_id: str,
        destination_connection_id: str,
        stage: str,
        dry_run: bool,
        started_at: datetime,
        completed_at: datetime,
        scanned_count: int,
        created_count: int,
        updated_count: int,
        skipped_count: int,
        failed_count: int,
        errors: list[str],
        summary: dict[str, Any],
    ) -> None:
        with self._cursor(commit=True) as cur:
            cur.execute(
                """
                INSERT INTO publishing.publish_runs (
                    run_id, destination_connection_id, project_id, stage, dry_run,
                    started_at, completed_at, scanned_count, created_count,
                    updated_count, skipped_count, failed_count, errors_json, summary_json
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb)
                """,
                (
                    run_id,
                    destination_connection_id,
                    self.project_id,
                    stage,
                    dry_run,
                    started_at,
                    completed_at,
                    scanned_count,
                    created_count,
                    updated_count,
                    skipped_count,
                    failed_count,
                    json.dumps(errors),
                    json.dumps(_json_safe(summary)),
                ),
            )

    # ------------------------------------------------------------------
    # Single-project entity snapshot queries (no project fields emitted)
    # ------------------------------------------------------------------

    def list_published_entity_ids(
        self,
        *,
        destination_connection_id: str,
        entity_types: Optional[tuple[str, ...]] = None,
    ) -> list[str]:
        filters = ["destination_connection_id = %s"]
        params: list[Any] = [destination_connection_id]
        if entity_types:
            filters.append("entity_type = ANY(%s)")
            params.append(list(entity_types))
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT DISTINCT entity_id
                FROM publishing.publishing_references
                WHERE {" AND ".join(filters)}
                ORDER BY entity_id ASC
                """,
                params,
            )
            return [row["entity_id"] for row in cur.fetchall()]

    def fetch_people_snapshots(
        self,
        *,
        limit: int = 25,
        entity_id: Optional[str] = None,
        entity_ids: Optional[list[str]] = None,
    ) -> list[PublishEntityPayload]:
        filters = ["p.project_id = %s"]
        params: list[Any] = [self.project_id]
        if entity_id:
            filters.append("p.id = %s")
            params.append(entity_id)
        if entity_ids is not None:
            if not entity_ids:
                return []
            filters.append("p.id = ANY(%s)")
            params.append(list(entity_ids))
        limit_sql = f"LIMIT {max(1, int(limit))}" if limit > 0 else ""

        payloads: list[PublishEntityPayload] = []
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    p.id,
                    p.name,
                    COUNT(DISTINCT pi.id) AS identity_count,
                    primary_pi.profile_url AS profile_url,
                    primary_pi.primary_handle AS primary_handle,
                    BOOL_OR(pc.id IS NOT NULL) AS is_primary_owner
                FROM canonical.people p
                LEFT JOIN canonical.platform_identities pi
                  ON pi.person_id = p.id AND pi.project_id = p.project_id
                LEFT JOIN canonical.platform_connections pc
                  ON pc.account_identity_id = pi.id AND pc.project_id = p.project_id
                LEFT JOIN LATERAL (
                    SELECT
                        NULLIF(BTRIM(pi2.profile_url), '') AS profile_url,
                        NULLIF(BTRIM(COALESCE(pi2.vanity_name, pi2.username, '')), '') AS primary_handle
                    FROM canonical.platform_identities pi2
                    LEFT JOIN canonical.platform_connections pc2
                      ON pc2.account_identity_id = pi2.id AND pc2.project_id = pi2.project_id
                    WHERE pi2.person_id = p.id
                      AND pi2.project_id = p.project_id
                    ORDER BY
                        (pc2.id IS NOT NULL) DESC,
                        (NULLIF(BTRIM(pi2.vanity_name), '') IS NOT NULL) DESC,
                        (NULLIF(BTRIM(pi2.profile_url), '') IS NOT NULL) DESC,
                        pi2.id ASC
                    LIMIT 1
                ) primary_pi ON TRUE
                WHERE {" AND ".join(filters)}
                GROUP BY p.id, p.name, primary_pi.profile_url, primary_pi.primary_handle
                ORDER BY is_primary_owner DESC, p.name ASC, p.id ASC
                {limit_sql}
                """,
                params,
            )
            for row in cur.fetchall():
                group_hint = "Primary Owner" if row.get("is_primary_owner") else "External Contacts"
                clean_name = (row.get("name") or "").strip()[:255] or row["id"]
                clean_profile = (row.get("profile_url") or "").strip() or None
                clean_handle = (row.get("primary_handle") or "").strip() or None
                payloads.append(
                    PublishEntityPayload(
                        entity_type="Person",
                        entity_id=row["id"],
                        item_name=clean_name,
                        group_hint=group_hint,
                        fields={
                            "canonical_id": row["id"],
                            "entity_type": "Person",
                            "linkedin_profile": clean_profile,
                            "primary_handle": clean_handle,
                            "identities_count": int(row.get("identity_count") or 0),
                        },
                    )
                )

            if not entity_id or not payloads:
                org_filters = ["pi.project_id = %s", "pi.identity_type = 'organization'"]
                org_params: list[Any] = [self.project_id]
                if entity_id:
                    org_filters.append("pi.id = %s")
                    org_params.append(entity_id)
                if entity_ids is not None:
                    org_filters.append("pi.id = ANY(%s)")
                    org_params.append(list(entity_ids))
                remaining = max(0, limit - len(payloads)) if limit > 0 else 0
                if limit <= 0 or remaining > 0:
                    org_limit_sql = f"LIMIT {remaining}" if limit > 0 else ""
                    cur.execute(
                        f"""
                        SELECT
                            pi.id,
                            COALESCE(
                                NULLIF(BTRIM(pi.display_name), ''),
                                NULLIF(BTRIM(pi.vanity_name), ''),
                                NULLIF(BTRIM(pi.username), ''),
                                pi.id
                            ) AS name,
                            NULLIF(BTRIM(pi.profile_url), '') AS profile_url,
                            NULLIF(BTRIM(COALESCE(pi.vanity_name, pi.username, '')), '') AS primary_handle
                        FROM canonical.platform_identities pi
                        WHERE {" AND ".join(org_filters)}
                        ORDER BY name ASC, pi.id ASC
                        {org_limit_sql}
                        """,
                        org_params,
                    )
                    for row in cur.fetchall():
                        clean_org_name = (row.get("name") or "").strip()[:255] or row["id"]
                        clean_org_profile = (row.get("profile_url") or "").strip() or None
                        clean_org_handle = (row.get("primary_handle") or "").strip() or None
                        payloads.append(
                            PublishEntityPayload(
                                entity_type="OrganizationIdentity",
                                entity_id=row["id"],
                                item_name=clean_org_name,
                                group_hint="Organizations",
                                fields={
                                    "canonical_id": row["id"],
                                    "entity_type": "Organization",
                                    "linkedin_profile": clean_org_profile,
                                    "primary_handle": clean_org_handle,
                                    "identities_count": 1,
                                },
                            )
                        )
        return payloads

    def fetch_conversation_snapshots(
        self,
        *,
        limit: int = 25,
        entity_id: Optional[str] = None,
        entity_ids: Optional[list[str]] = None,
    ) -> list[PublishEntityPayload]:
        return self._fetch_thread_snapshots(
            conversation_type="direct_message",
            entity_type="Conversation",
            limit=limit,
            entity_id=entity_id,
            entity_ids=entity_ids,
        )

    def fetch_post_snapshots(
        self,
        *,
        limit: int = 25,
        entity_id: Optional[str] = None,
        entity_ids: Optional[list[str]] = None,
    ) -> list[PublishEntityPayload]:
        return self._fetch_thread_snapshots(
            conversation_type="feed_post",
            entity_type="FeedPost",
            limit=limit,
            entity_id=entity_id,
            entity_ids=entity_ids,
        )

    def _fetch_thread_snapshots(
        self,
        *,
        conversation_type: str,
        entity_type: str,
        limit: int,
        entity_id: Optional[str],
        entity_ids: Optional[list[str]] = None,
    ) -> list[PublishEntityPayload]:
        filters = [
            "c.project_id = %s",
            "COALESCE(c.conversation_type, 'direct_message') = %s",
        ]
        params: list[Any] = [self.project_id, conversation_type]
        if entity_id:
            filters.append("c.id = %s")
            params.append(entity_id)
        if entity_ids is not None:
            if not entity_ids:
                return []
            filters.append("c.id = ANY(%s)")
            params.append(list(entity_ids))
        limit_sql = f"LIMIT {max(1, int(limit))}" if limit > 0 else ""

        payloads: list[PublishEntityPayload] = []
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    c.id,
                    c.subject,
                    c.source_url,
                    MAX(CASE WHEN er.external_namespace = 'linkedin:thread' THEN er.external_id END) AS thread_external_id,
                    MAX(CASE WHEN POSITION('urn:li:' IN er.external_id) = 1 THEN er.external_id END) AS post_external_urn,
                    c.revision,
                    c.updated_at,
                    COALESCE(ca.is_spam, FALSE) AS is_spam,
                    ca.spam_reason,
                    COALESCE(ca.action_owner, 'none') AS action_owner,
                    COALESCE(ca.action_status, 'no_action') AS action_status,
                    ca.action_summary,
                    ca.action_due_at,
                    msg_agg.initial_contact,
                    msg_agg.latest_activity,
                    COALESCE(msg_agg.message_count, 0) AS message_count,
                    ARRAY_REMOVE(ARRAY_AGG(DISTINCT ci.intent_id), NULL) AS intent_ids,
                    MAX(CASE WHEN SPLIT_PART(ci.intent_id, '.', 1) = 'other_review' THEN ci.llm_description END) AS other_intent_details,
                    ARRAY_REMOVE(ARRAY_AGG(DISTINCT ev.name), NULL) AS event_names
                FROM canonical.conversations c
                LEFT JOIN canonical.external_references er
                  ON er.entity_type = 'Conversation' AND er.entity_id = c.id
                LEFT JOIN enrichment.conversation_assessments ca ON ca.conversation_id = c.id
                LEFT JOIN enrichment.conversation_intents ci ON ci.conversation_id = c.id
                LEFT JOIN enrichment.conversation_events ce ON ce.conversation_id = c.id
                LEFT JOIN enrichment.events ev ON ev.id = ce.event_id
                LEFT JOIN (
                    SELECT
                        conversation_id,
                        MIN(created_at) AS initial_contact,
                        MAX(created_at) AS latest_activity,
                        COUNT(*) AS message_count
                    FROM canonical.messages
                    GROUP BY conversation_id
                ) msg_agg ON msg_agg.conversation_id = c.id
                WHERE {" AND ".join(filters)}
                GROUP BY
                    c.id, c.subject, c.source_url, c.revision, c.updated_at,
                    ca.is_spam, ca.spam_reason, ca.action_owner, ca.action_status,
                    ca.action_summary, ca.action_due_at,
                    msg_agg.initial_contact, msg_agg.latest_activity, msg_agg.message_count
                ORDER BY msg_agg.latest_activity DESC NULLS LAST, c.updated_at DESC, c.id ASC
                {limit_sql}
                """,
                params,
            )
            rows = cur.fetchall()
            if not rows:
                return []

            conv_ids = [r["id"] for r in rows]

            cur.execute(
                """
                SELECT
                    cp.conversation_id,
                    pi.id AS identity_id,
                    pi.person_id,
                    pi.identity_type,
                    (pc.id IS NOT NULL) AS is_owner
                FROM canonical.conversation_participants cp
                JOIN canonical.platform_identities pi ON pi.id = cp.platform_identity_id
                LEFT JOIN canonical.platform_connections pc
                  ON pc.account_identity_id = pi.id AND pc.project_id = pi.project_id
                WHERE cp.conversation_id = ANY(%s)
                  AND pi.project_id = %s
                ORDER BY cp.conversation_id ASC, pi.id ASC
                """,
                (conv_ids, self.project_id),
            )
            participants_by_conv: dict[str, list[dict[str, Any]]] = {}
            for pr in cur.fetchall():
                participants_by_conv.setdefault(pr["conversation_id"], []).append(pr)

            cur.execute(
                """
                SELECT DISTINCT ON (conversation_id) conversation_id, draft_text
                FROM enrichment.reply_suggestions
                WHERE conversation_id = ANY(%s)
                  AND project_id = %s
                ORDER BY conversation_id, updated_at DESC, created_at DESC
                """,
                (conv_ids, self.project_id),
            )
            draft_by_conv = {r["conversation_id"]: r["draft_text"] for r in cur.fetchall()}

            cur.execute(
                """
                SELECT
                    m.id,
                    m.conversation_id,
                    m.type,
                    m.content,
                    m.created_at,
                    m.relative_timestamp,
                    COALESCE(p.name, pi.display_name, pi.vanity_name, 'Unknown') AS author_name,
                    pi.id AS author_identity_id,
                    pi.person_id AS author_person_id
                FROM canonical.messages m
                LEFT JOIN canonical.platform_identities pi ON pi.id = m.author_identity_id
                LEFT JOIN canonical.people p ON p.id = pi.person_id
                WHERE m.conversation_id = ANY(%s)
                  AND m.project_id = %s
                ORDER BY m.created_at ASC, m.id ASC
                """,
                (conv_ids, self.project_id),
            )
            messages_by_conv: dict[str, list[dict[str, Any]]] = {}
            for mr in cur.fetchall():
                messages_by_conv.setdefault(mr["conversation_id"], []).append(mr)

            cur.execute(
                """
                SELECT m.conversation_id, mn.mentioned_identity_id, pi.person_id AS mentioned_person_id
                FROM canonical.mentions mn
                JOIN canonical.messages m ON m.id = mn.message_id
                LEFT JOIN canonical.platform_identities pi ON pi.id = mn.mentioned_identity_id
                WHERE m.conversation_id = ANY(%s)
                  AND mn.project_id = %s
                """,
                (conv_ids, self.project_id),
            )
            mentions_by_conv: dict[str, list[dict[str, Any]]] = {}
            for mnr in cur.fetchall():
                mentions_by_conv.setdefault(mnr["conversation_id"], []).append(mnr)

            for row in rows:
                cid = row["id"]
                msgs = messages_by_conv.get(cid, [])
                intent_ids = sorted(set(row.get("intent_ids") or []))
                primary_cat = intent_ids[0].split(".")[0] if intent_ids else None
                updates = tuple(
                    {
                        "message_id": m["id"],
                        "type": m["type"],
                        "author_name": m["author_name"],
                        "timestamp": m.get("relative_timestamp")
                        or (_json_safe(m.get("created_at"))),
                        "content": m["content"],
                    }
                    for m in msgs
                )
                part_entity_refs = list(
                    dict.fromkeys(
                        p.get("person_id") or p["identity_id"]
                        for p in participants_by_conv.get(cid, [])
                        if (p.get("person_id") or p["identity_id"])
                        and (entity_type != "Conversation" or not p.get("is_owner"))
                    )
                )

                if entity_type == "FeedPost":
                    feed_msgs = [m for m in msgs if m["type"] in ("feed_post", "post")]
                    post_msg = feed_msgs[0] if feed_msgs else (msgs[0] if msgs else None)
                    author_ref = (
                        (post_msg.get("author_person_id") or post_msg.get("author_identity_id"))
                        if post_msg
                        else None
                    )
                    comment_author_refs = [
                        m.get("author_person_id") or m.get("author_identity_id")
                        for m in msgs
                        if m.get("type") == "comment"
                        and (m.get("author_person_id") or m.get("author_identity_id"))
                    ]
                    commenters = list(
                        dict.fromkeys(
                            ref
                            for ref in [*part_entity_refs, *comment_author_refs]
                            if ref and ref != author_ref
                        )
                    )
                    mentioned_refs = list(
                        dict.fromkeys(
                            [
                                mnr.get("mentioned_person_id") or mnr.get("mentioned_identity_id")
                                for mnr in mentions_by_conv.get(cid, [])
                                if mnr.get("mentioned_person_id") or mnr.get("mentioned_identity_id")
                            ]
                        )
                    )
                    group_hint = "Mentioned Posts" if mentioned_refs else "Other Captured Posts"
                    post_url = (row.get("source_url") or "").strip() or None
                    if not post_url and row.get("post_external_urn"):
                        urn_txt = str(row["post_external_urn"]).strip()
                        if urn_txt:
                            post_url = f"https://www.linkedin.com/feed/update/{urn_txt}/"
                    fields: dict[str, Any] = {
                        "canonical_id": cid,
                        "post_author_ref": author_ref,
                        "commenter_refs": commenters,
                        "mentioned_entity_refs": mentioned_refs,
                        "post_content": post_msg["content"] if post_msg else "",
                        "intent_category": primary_cat,
                        "intents": intent_ids,
                        "other_intent_details": row.get("other_intent_details"),
                        "is_spam": bool(row.get("is_spam")),
                        "action_owner": row.get("action_owner"),
                        "action_status": row.get("action_status"),
                        "post_url": post_url,
                        "posted_at": _json_safe(post_msg.get("created_at") if post_msg else row.get("initial_contact")),
                        "comments_count": len([m for m in msgs if m["type"] == "comment"]),
                        "mentions_count": len(mentions_by_conv.get(cid, [])),
                    }
                else:
                    group_hint = _conversation_group_hint(
                        action_owner=row.get("action_owner"),
                        action_status=row.get("action_status"),
                        is_spam=bool(row.get("is_spam")),
                    )
                    thread_url = (row.get("source_url") or "").strip() or None
                    if not thread_url and row.get("thread_external_id"):
                        ext_tid = str(row["thread_external_id"]).strip()
                        if ext_tid:
                            thread_url = f"https://www.linkedin.com/messaging/thread/{ext_tid}/"
                    fields = {
                        "canonical_id": cid,
                        "participant_refs": part_entity_refs,
                        "intent_category": primary_cat,
                        "intents": intent_ids,
                        "other_intent_details": row.get("other_intent_details"),
                        "action_owner": row.get("action_owner"),
                        "action_status": row.get("action_status"),
                        "action_summary": row.get("action_summary"),
                        "action_due": _json_safe(row.get("action_due_at")),
                        "is_spam": bool(row.get("is_spam")),
                        "spam_reason": row.get("spam_reason"),
                        "event": ", ".join(sorted(set(row.get("event_names") or []))) or None,
                        "draft_reply": draft_by_conv.get(cid),
                        "initial_contact": _json_safe(row.get("initial_contact")),
                        "latest_activity": _json_safe(row.get("latest_activity")),
                        "message_count": int(row.get("message_count") or len(msgs)),
                        "thread_link": thread_url,
                    }

                raw_subject = (row.get("subject") or "").strip()
                if not raw_subject and entity_type == "FeedPost" and msgs:
                    lead_msg = next(
                        (m for m in msgs if m.get("type") in ("feed_post", "post")),
                        msgs[0],
                    )
                    excerpt = " ".join(str(lead_msg.get("content") or "").split())[:80]
                    author_lbl = str(lead_msg.get("author_name") or "").strip()
                    if author_lbl and excerpt:
                        raw_subject = f"{author_lbl}: {excerpt}"
                    elif author_lbl or excerpt:
                        raw_subject = author_lbl or excerpt
                payloads.append(
                    PublishEntityPayload(
                        entity_type=entity_type,
                        entity_id=cid,
                        item_name=(raw_subject or cid)[:255],
                        group_hint=group_hint,
                        fields=fields,
                        updates=updates,
                    )
                )
        return payloads

    def fetch_notification_snapshots(
        self,
        *,
        limit: int = 25,
        entity_id: Optional[str] = None,
        entity_ids: Optional[list[str]] = None,
    ) -> list[PublishEntityPayload]:
        filters = ["n.project_id = %s"]
        params: list[Any] = [self.project_id]
        if entity_id:
            filters.append("n.id = %s")
            params.append(entity_id)
        if entity_ids is not None:
            if not entity_ids:
                return []
            filters.append("n.id = ANY(%s)")
            params.append(list(entity_ids))
        limit_sql = f"LIMIT {max(1, int(limit))}" if limit > 0 else ""

        payloads: list[PublishEntityPayload] = []
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    n.id,
                    n.type,
                    n.summary,
                    n.source_url,
                    n.target_url,
                    n.related_object_type,
                    n.related_object_id,
                    n.created_at,
                    n.read_at,
                    n.recipient_identity_id,
                    pi_rec.person_id AS recipient_person_id,
                    n.actor_identity_id,
                    pi_act.person_id AS actor_person_id,
                    COALESCE(p_act.name, pi_act.display_name, pi_act.vanity_name, post_author_lat.author_name) AS actor_name,
                    COALESCE(c_direct.id, c_by_urn.id) AS resolved_related_conv_id,
                    COALESCE(c_direct.conversation_type, c_by_urn.conversation_type) AS resolved_related_conv_type,
                    post_author_lat.author_ref AS post_author_ref,
                    COALESCE(na.is_spam, FALSE) AS is_spam,
                    COALESCE(na.action_status, 'no_action') AS action_status,
                    ARRAY_REMOVE(ARRAY_AGG(DISTINCT ni.intent_id), NULL) AS intent_ids
                FROM canonical.notifications n
                LEFT JOIN canonical.platform_identities AS pi_rec ON pi_rec.id = n.recipient_identity_id
                LEFT JOIN canonical.platform_identities pi_act ON pi_act.id = n.actor_identity_id
                LEFT JOIN canonical.people p_act ON p_act.id = pi_act.person_id
                LEFT JOIN canonical.conversations AS c_direct
                  ON n.related_object_type = 'Conversation'
                 AND c_direct.id = n.related_object_id
                 AND c_direct.project_id = n.project_id
                LEFT JOIN LATERAL (
                    SELECT c_sub.id, c_sub.conversation_type
                    FROM canonical.external_references AS er_post
                    JOIN canonical.conversations AS c_sub
                      ON c_sub.id = er_post.entity_id
                     AND c_sub.project_id = er_post.project_id
                    WHERE n.related_object_type = 'Conversation'
                      AND c_direct.id IS NULL
                      AND er_post.project_id = n.project_id
                      AND er_post.entity_type = 'Conversation'
                      AND er_post.external_id = n.related_object_id
                    LIMIT 1
                ) AS c_by_urn ON TRUE
                LEFT JOIN LATERAL (
                    SELECT
                        COALESCE(pi_pm.person_id, pi_pm.id) AS author_ref,
                        COALESCE(p_pm.name, pi_pm.display_name, pi_pm.vanity_name) AS author_name
                    FROM canonical.messages AS post_msg
                    LEFT JOIN canonical.platform_identities AS pi_pm ON pi_pm.id = post_msg.author_identity_id
                    LEFT JOIN canonical.people AS p_pm ON p_pm.id = pi_pm.person_id
                    WHERE post_msg.conversation_id = COALESCE(c_direct.id, c_by_urn.id)
                      AND post_msg.project_id = n.project_id
                      AND post_msg.type IN ('feed_post', 'post')
                    ORDER BY post_msg.created_at ASC, post_msg.id ASC
                    LIMIT 1
                ) AS post_author_lat ON TRUE
                LEFT JOIN enrichment.notification_assessments na ON na.notification_id = n.id
                LEFT JOIN enrichment.notification_intents ni ON ni.notification_id = n.id
                WHERE {" AND ".join(filters)}
                GROUP BY
                    n.id, n.type, n.summary, n.source_url, n.target_url,
                    n.related_object_type, n.related_object_id,
                    n.created_at, n.read_at, n.recipient_identity_id, pi_rec.person_id,
                    n.actor_identity_id, pi_act.person_id,
                    p_act.name, pi_act.display_name, pi_act.vanity_name,
                    c_direct.id, c_direct.conversation_type,
                    c_by_urn.id, c_by_urn.conversation_type,
                    post_author_lat.author_ref, post_author_lat.author_name,
                    na.is_spam, na.action_status
                ORDER BY n.created_at DESC, n.id ASC
                {limit_sql}
                """,
                params,
            )
            notif_rows = cur.fetchall()
            if not notif_rows:
                return []

            resolved_post_ids_by_notif: dict[str, Optional[str]] = {}
            for row in notif_rows:
                rel_conv_type = row.get("resolved_related_conv_type")
                candidate_conv_id = row.get("resolved_related_conv_id")
                if not candidate_conv_id and row.get("related_object_type") == "Conversation":
                    raw_rel = str(row.get("related_object_id") or "").strip()
                    if raw_rel and not raw_rel.startswith("urn:li:"):
                        candidate_conv_id = raw_rel
                if rel_conv_type and rel_conv_type != "feed_post":
                    candidate_conv_id = None
                resolved_post_ids_by_notif[row["id"]] = candidate_conv_id

            linked_post_ids = list(
                dict.fromkeys(pid for pid in resolved_post_ids_by_notif.values() if pid)
            )
            mentions_by_post: dict[str, list[str]] = {}
            if linked_post_ids:
                cur.execute(
                    """
                    SELECT m.conversation_id, mn.mentioned_identity_id, pi.person_id AS mentioned_person_id
                    FROM canonical.mentions mn
                    JOIN canonical.messages m ON m.id = mn.message_id
                    LEFT JOIN canonical.platform_identities pi ON pi.id = mn.mentioned_identity_id
                    WHERE m.conversation_id = ANY(%s)
                      AND mn.project_id = %s
                    """,
                    (linked_post_ids, self.project_id),
                )
                for mnr in cur.fetchall():
                    m_ref = mnr.get("mentioned_person_id") or mnr.get("mentioned_identity_id")
                    if m_ref:
                        bucket = mentions_by_post.setdefault(mnr["conversation_id"], [])
                        if m_ref not in bucket:
                            bucket.append(m_ref)

            for row in notif_rows:
                notif_type = row["type"]
                if notif_type == "mention":
                    group_hint = "Read Mentions" if row.get("read_at") else "Unread Mentions"
                elif notif_type in ("comment", "repost"):
                    group_hint = "Comments & Reposts"
                else:
                    group_hint = "Other Notifications"

                actor_ref = (
                    row.get("actor_person_id")
                    or row.get("actor_identity_id")
                    or row.get("post_author_ref")
                )
                source_post_id = resolved_post_ids_by_notif.get(row["id"])
                mentioned_refs = list(mentions_by_post.get(source_post_id or "", []))
                if not mentioned_refs and notif_type == "mention":
                    rec_ref = row.get("recipient_person_id") or row.get("recipient_identity_id")
                    if rec_ref:
                        mentioned_refs = [rec_ref]

                target_link = (row.get("target_url") or row.get("source_url") or "").strip() or None
                if not target_link:
                    raw_rel = str(row.get("related_object_id") or "").strip()
                    if raw_rel.startswith("urn:li:"):
                        target_link = f"https://www.linkedin.com/feed/update/{raw_rel}/"

                summary_text = (
                    (row.get("summary") or "").strip()
                    or f"{row.get('actor_name') or 'Someone'} ({notif_type})"
                )
                payloads.append(
                    PublishEntityPayload(
                        entity_type="Notification",
                        entity_id=row["id"],
                        item_name=summary_text[:120],
                        group_hint=group_hint,
                        fields={
                            "canonical_id": row["id"],
                            "notification_type": notif_type,
                            "read_state": "Read" if row.get("read_at") else "Unread",
                            "actor_ref": actor_ref,
                            "mentioned_entity_refs": mentioned_refs,
                            "source_post_id": source_post_id,
                            "notification_intents": sorted(set(row.get("intent_ids") or [])),
                            "action_status": row.get("action_status"),
                            "is_spam": bool(row.get("is_spam")),
                            "context_snippet": row.get("summary"),
                            "occurred_at": _json_safe(row.get("created_at")),
                            "target_link": target_link,
                        },
                    )
                )
        return payloads

    def fetch_standalone_mention_snapshots(
        self,
        *,
        limit: int = 25,
        entity_id: Optional[str] = None,
        entity_ids: Optional[list[str]] = None,
    ) -> list[PublishEntityPayload]:
        """Fetch @mention records on feed_post threads that have no linked canonical.notifications row."""
        filters = [
            "mn.project_id = %s",
            "COALESCE(c_post.conversation_type, 'direct_message') = 'feed_post'",
            """NOT EXISTS (
                SELECT 1
                FROM canonical.notifications AS n_chk
                LEFT JOIN canonical.external_references AS er_chk
                  ON er_chk.project_id = c_post.project_id
                 AND er_chk.entity_type = 'Conversation'
                 AND er_chk.entity_id = c_post.id
                WHERE n_chk.project_id = mn.project_id
                  AND n_chk.related_object_type = 'Conversation'
                  AND (n_chk.related_object_id = c_post.id OR n_chk.related_object_id = er_chk.external_id)
            )""",
        ]
        params: list[Any] = [self.project_id]
        if entity_id:
            filters.append("mn.id = %s")
            params.append(entity_id)
        if entity_ids is not None:
            if not entity_ids:
                return []
            filters.append("mn.id = ANY(%s)")
            params.append(list(entity_ids))
        limit_sql = f"LIMIT {max(1, int(limit))}" if limit > 0 else ""

        payloads: list[PublishEntityPayload] = []
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    mn.id,
                    mn.mention_text,
                    mn.mentioned_identity_id,
                    pi_mnt.person_id AS mentioned_person_id,
                    COALESCE(p_mnt.name, pi_mnt.display_name, pi_mnt.vanity_name, mn.mention_text) AS mentioned_name,
                    msg.id AS message_id,
                    msg.type AS message_type,
                    msg.content AS message_content,
                    COALESCE(msg.created_at, mn.created_at) AS occurred_at,
                    pi_auth.id AS author_identity_id,
                    pi_auth.person_id AS author_person_id,
                    COALESCE(p_auth.name, pi_auth.display_name, pi_auth.vanity_name, 'Someone') AS author_name,
                    c_post.id AS post_id,
                    c_post.source_url AS post_url,
                    MAX(CASE WHEN POSITION('urn:li:' IN er_p.external_id) = 1 THEN er_p.external_id END) AS post_external_urn
                FROM canonical.mentions AS mn
                JOIN canonical.messages AS msg ON msg.id = mn.message_id
                JOIN canonical.conversations AS c_post ON c_post.id = msg.conversation_id
                LEFT JOIN canonical.platform_identities AS pi_mnt ON pi_mnt.id = mn.mentioned_identity_id
                LEFT JOIN canonical.people AS p_mnt ON p_mnt.id = pi_mnt.person_id
                LEFT JOIN canonical.platform_identities AS pi_auth ON pi_auth.id = msg.author_identity_id
                LEFT JOIN canonical.people AS p_auth ON p_auth.id = pi_auth.person_id
                LEFT JOIN canonical.external_references AS er_p
                  ON er_p.project_id = c_post.project_id
                 AND er_p.entity_type = 'Conversation'
                 AND er_p.entity_id = c_post.id
                WHERE {" AND ".join(filters)}
                GROUP BY
                    mn.id, mn.mention_text, mn.mentioned_identity_id, pi_mnt.person_id,
                    p_mnt.name, pi_mnt.display_name, pi_mnt.vanity_name,
                    msg.id, msg.type, msg.content, msg.created_at, mn.created_at,
                    pi_auth.id, pi_auth.person_id, p_auth.name, pi_auth.display_name, pi_auth.vanity_name,
                    c_post.id, c_post.source_url
                ORDER BY COALESCE(msg.created_at, mn.created_at) DESC, mn.id ASC
                {limit_sql}
                """,
                params,
            )
            for row in cur.fetchall():
                actor_ref = row.get("author_person_id") or row.get("author_identity_id")
                mentioned_ref = row.get("mentioned_person_id") or row.get("mentioned_identity_id")
                target_link = (row.get("post_url") or "").strip() or None
                if not target_link and row.get("post_external_urn"):
                    urn_txt = str(row["post_external_urn"]).strip()
                    if urn_txt:
                        target_link = f"https://www.linkedin.com/feed/update/{urn_txt}/"
                msg_type = str(row.get("message_type") or "feed_post")
                default_intent = (
                    "social_engagement.comment_mention"
                    if msg_type == "comment"
                    else "social_engagement.post_mention"
                )
                where_lbl = "a comment" if msg_type == "comment" else "a post"
                item_title = (
                    f"{row.get('author_name') or 'Someone'} mentioned "
                    f"{row.get('mentioned_name') or 'someone'} in {where_lbl}"
                )[:120]
                snippet = " ".join(str(row.get("message_content") or "").split())[:500] or item_title
                payloads.append(
                    PublishEntityPayload(
                        entity_type="Mention",
                        entity_id=row["id"],
                        item_name=item_title,
                        group_hint="Read Mentions",
                        fields={
                            "canonical_id": row["id"],
                            "notification_type": "mention",
                            "read_state": "Read",
                            "actor_ref": actor_ref,
                            "mentioned_entity_refs": [mentioned_ref] if mentioned_ref else [],
                            "source_post_id": row.get("post_id"),
                            "notification_intents": [default_intent],
                            "action_status": "no_action",
                            "is_spam": False,
                            "context_snippet": snippet,
                            "occurred_at": _json_safe(row.get("occurred_at")),
                            "target_link": target_link,
                        },
                    )
                )
        return payloads

    def fetch_snapshots(
        self,
        *,
        stage: str = "all",
        limit: int = 25,
        entity_id: Optional[str] = None,
    ) -> list[PublishEntityPayload]:
        stage_norm = (stage or "all").strip().lower()
        if stage_norm == "people":
            return self.fetch_people_snapshots(limit=limit, entity_id=entity_id)
        if stage_norm == "conversations":
            return self.fetch_conversation_snapshots(limit=limit, entity_id=entity_id)
        if stage_norm == "posts":
            return self.fetch_post_snapshots(limit=limit, entity_id=entity_id)
        if stage_norm == "notifications":
            snaps = self.fetch_notification_snapshots(limit=limit, entity_id=entity_id)
            if entity_id:
                if not snaps:
                    snaps = self.fetch_standalone_mention_snapshots(limit=limit, entity_id=entity_id)
            elif limit <= 0:
                snaps.extend(self.fetch_standalone_mention_snapshots(limit=0))
            elif len(snaps) < limit:
                snaps.extend(self.fetch_standalone_mention_snapshots(limit=limit - len(snaps)))
            return snaps
        if stage_norm != "all":
            raise ValueError(f"Unsupported publish stage '{stage}'")

        results: list[PublishEntityPayload] = []
        fetchers = (
            self.fetch_people_snapshots,
            self.fetch_conversation_snapshots,
            self.fetch_post_snapshots,
            self.fetch_notification_snapshots,
            self.fetch_standalone_mention_snapshots,
        )
        for fetcher in fetchers:
            if limit > 0:
                remaining = limit - len(results)
                if remaining <= 0:
                    break
                results.extend(fetcher(limit=remaining, entity_id=entity_id))
            else:
                results.extend(fetcher(limit=0, entity_id=entity_id))
        return results
