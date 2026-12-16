from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from typing import Any, Callable, Iterator, Optional


def _default_connect(database_url: str) -> Any:
    import psycopg
    from psycopg.rows import dict_row

    return psycopg.connect(database_url, row_factory=dict_row)


def _json_safe(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


SCHEMA_TABLES: list[dict[str, Any]] = [
    {"id": "canonical.projects", "schema": "canonical", "label": "Projects", "x": 40, "y": 40},
    {"id": "canonical.people", "schema": "canonical", "label": "People", "x": 280, "y": 40},
    {"id": "canonical.platform_identities", "schema": "canonical", "label": "Platform Identities", "x": 280, "y": 170},
    {"id": "canonical.platform_connections", "schema": "canonical", "label": "Connections", "x": 40, "y": 170},
    {"id": "canonical.conversations", "schema": "canonical", "label": "Conversations", "x": 540, "y": 170},
    {"id": "canonical.conversation_participants", "schema": "canonical", "label": "Participants", "x": 410, "y": 300},
    {"id": "canonical.messages", "schema": "canonical", "label": "Messages", "x": 540, "y": 410},
    {"id": "canonical.mentions", "schema": "canonical", "label": "Mentions", "x": 280, "y": 410},
    {"id": "canonical.notifications", "schema": "canonical", "label": "Notifications", "x": 540, "y": 40},
    {"id": "enrichment.intents", "schema": "enrichment", "label": "Intents Taxonomy", "x": 820, "y": 40},
    {"id": "enrichment.conversation_intents", "schema": "enrichment", "label": "Conv. Intents", "x": 820, "y": 170},
    {"id": "enrichment.conversation_assessments", "schema": "enrichment", "label": "Conv. Assessments", "x": 820, "y": 285},
    {"id": "enrichment.notification_intents", "schema": "enrichment", "label": "Notif. Intents", "x": 820, "y": 400},
    {"id": "enrichment.events", "schema": "enrichment", "label": "Events", "x": 820, "y": 510},
    {"id": "ingestor.capture_files", "schema": "ingestor", "label": "Capture Files", "x": 40, "y": 410},
]

SCHEMA_EDGES: list[dict[str, str]] = [
    {"from": "canonical.platform_identities", "to": "canonical.people", "label": "person_id"},
    {"from": "canonical.platform_connections", "to": "canonical.platform_identities", "label": "account_identity_id"},
    {"from": "canonical.conversation_participants", "to": "canonical.conversations", "label": "conversation_id"},
    {"from": "canonical.conversation_participants", "to": "canonical.platform_identities", "label": "platform_identity_id"},
    {"from": "canonical.messages", "to": "canonical.conversations", "label": "conversation_id"},
    {"from": "canonical.messages", "to": "canonical.platform_identities", "label": "author_identity_id"},
    {"from": "canonical.mentions", "to": "canonical.messages", "label": "message_id"},
    {"from": "canonical.mentions", "to": "canonical.platform_identities", "label": "mentioned_identity_id"},
    {"from": "canonical.notifications", "to": "canonical.platform_identities", "label": "actor / recipient"},
    {"from": "canonical.notifications", "to": "canonical.conversations", "label": "related_object_id"},
    {"from": "enrichment.conversation_intents", "to": "canonical.conversations", "label": "conversation_id"},
    {"from": "enrichment.conversation_intents", "to": "enrichment.intents", "label": "intent_id"},
    {"from": "enrichment.conversation_assessments", "to": "canonical.conversations", "label": "conversation_id"},
    {"from": "enrichment.notification_intents", "to": "canonical.notifications", "label": "notification_id"},
    {"from": "enrichment.notification_intents", "to": "enrichment.intents", "label": "intent_id"},
    {"from": "enrichment.events", "to": "canonical.conversations", "label": "conversation_events"},
]


class PostgresViewerRepository:
    """Read-only PostgreSQL repository powering the CRM & Relationship Explorer webapp."""

    def __init__(
        self,
        database_url: str,
        *,
        connect_fn: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self.database_url = database_url.replace("postgresql+psycopg://", "postgresql://", 1)
        self._connect_fn = connect_fn or _default_connect

    @contextmanager
    def _cursor(self) -> Iterator[Any]:
        conn = self._connect_fn(self.database_url)
        try:
            with conn.cursor() as cur:
                yield cur
        finally:
            conn.close()

    def ping(self) -> bool:
        with self._cursor() as cur:
            cur.execute("SELECT 1 AS ok")
            row = cur.fetchone()
            return bool(row and row.get("ok") == 1)

    def get_overview(self, *, project_id: Optional[str] = None) -> dict[str, Any]:
        with self._cursor() as cur:
            cur.execute("SELECT id, name, created_at FROM canonical.projects ORDER BY id ASC")
            projects = _json_safe(cur.fetchall())

            def _count(sql: str, params: tuple[Any, ...] = ()) -> int:
                cur.execute(sql, params)
                row = cur.fetchone()
                return int(row["cnt"]) if row else 0

            p_where = " WHERE project_id = %s" if project_id else ""
            p_params: tuple[Any, ...] = (project_id,) if project_id else ()

            counts = {
                "projects": _count("SELECT COUNT(*) AS cnt FROM canonical.projects"),
                "people": _count(f"SELECT COUNT(*) AS cnt FROM canonical.people{p_where}", p_params),
                "identities": _count(f"SELECT COUNT(*) AS cnt FROM canonical.platform_identities{p_where}", p_params),
                "personIdentities": _count(
                    f"SELECT COUNT(*) AS cnt FROM canonical.platform_identities{p_where}"
                    + (" AND " if project_id else " WHERE ")
                    + "identity_type = 'person'",
                    p_params,
                ),
                "organizationIdentities": _count(
                    f"SELECT COUNT(*) AS cnt FROM canonical.platform_identities{p_where}"
                    + (" AND " if project_id else " WHERE ")
                    + "identity_type = 'organization'",
                    p_params,
                ),
                "connections": _count(f"SELECT COUNT(*) AS cnt FROM canonical.platform_connections{p_where}", p_params),
                "conversations": _count(f"SELECT COUNT(*) AS cnt FROM canonical.conversations{p_where}", p_params),
                "directMessages": _count(
                    f"SELECT COUNT(*) AS cnt FROM canonical.conversations{p_where}"
                    + (" AND " if project_id else " WHERE ")
                    + "COALESCE(conversation_type, 'direct_message') = 'direct_message'",
                    p_params,
                ),
                "feedPosts": _count(
                    f"SELECT COUNT(*) AS cnt FROM canonical.conversations{p_where}"
                    + (" AND " if project_id else " WHERE ")
                    + "conversation_type = 'feed_post'",
                    p_params,
                ),
                "messages": _count(f"SELECT COUNT(*) AS cnt FROM canonical.messages{p_where}", p_params),
                "mentions": _count(f"SELECT COUNT(*) AS cnt FROM canonical.mentions{p_where}", p_params),
                "notifications": _count(f"SELECT COUNT(*) AS cnt FROM canonical.notifications{p_where}", p_params),
                "conversationIntents": _count(f"SELECT COUNT(*) AS cnt FROM enrichment.conversation_intents{p_where}", p_params),
                "notificationIntents": _count(f"SELECT COUNT(*) AS cnt FROM enrichment.notification_intents{p_where}", p_params),
                "events": _count(f"SELECT COUNT(*) AS cnt FROM enrichment.events{p_where}", p_params),
                "captureFiles": _count(
                    "SELECT COUNT(*) AS cnt FROM ingestor.capture_files"
                    + (" WHERE project_name = %s" if project_id else ""),
                    p_params,
                ),
                "spamFlagged": _count(
                    f"SELECT COUNT(*) AS cnt FROM enrichment.conversation_assessments{p_where}"
                    + (" AND " if project_id else " WHERE ")
                    + "is_spam = TRUE",
                    p_params,
                ),
                "openOwnerActions": _count(
                    f"SELECT COUNT(*) AS cnt FROM enrichment.conversation_assessments{p_where}"
                    + (" AND " if project_id else " WHERE ")
                    + "action_owner = 'owner' AND action_status = 'awaiting_our_reply'",
                    p_params,
                ),
            }

            cur.execute(
                f"""
                WITH conv_cnt AS (
                    SELECT intent_id, COUNT(DISTINCT conversation_id) AS cnt
                    FROM enrichment.conversation_intents
                    {p_where}
                    GROUP BY intent_id
                ),
                notif_cnt AS (
                    SELECT intent_id, COUNT(DISTINCT notification_id) AS cnt
                    FROM enrichment.notification_intents
                    {p_where}
                    GROUP BY intent_id
                )
                SELECT i.id AS intent_id,
                       i.name,
                       COALESCE(c.cnt, 0) AS conversation_count,
                       COALESCE(n.cnt, 0) AS notification_count
                FROM enrichment.intents i
                LEFT JOIN conv_cnt c ON c.intent_id = i.id
                LEFT JOIN notif_cnt n ON n.intent_id = i.id
                WHERE COALESCE(c.cnt, 0) > 0 OR COALESCE(n.cnt, 0) > 0
                ORDER BY (COALESCE(c.cnt, 0) + COALESCE(n.cnt, 0)) DESC, i.id ASC
                LIMIT 30
                """,
                (project_id, project_id) if project_id else (),
            )
            top_intents = _json_safe(cur.fetchall())

            table_counts = {
                "canonical.projects": counts["projects"],
                "canonical.people": counts["people"],
                "canonical.platform_identities": counts["identities"],
                "canonical.platform_connections": counts["connections"],
                "canonical.conversations": counts["conversations"],
                "canonical.conversation_participants": _count(
                    "SELECT COUNT(*) AS cnt FROM canonical.conversation_participants cp"
                    + (" JOIN canonical.conversations c ON c.id = cp.conversation_id WHERE c.project_id = %s" if project_id else ""),
                    p_params,
                ),
                "canonical.messages": counts["messages"],
                "canonical.mentions": counts["mentions"],
                "canonical.notifications": counts["notifications"],
                "enrichment.intents": _count("SELECT COUNT(*) AS cnt FROM enrichment.intents"),
                "enrichment.conversation_intents": counts["conversationIntents"],
                "enrichment.conversation_assessments": _count(
                    f"SELECT COUNT(*) AS cnt FROM enrichment.conversation_assessments{p_where}",
                    p_params,
                ),
                "enrichment.notification_intents": counts["notificationIntents"],
                "enrichment.events": counts["events"],
                "ingestor.capture_files": counts["captureFiles"],
            }
            schema_nodes = [
                {**t, "rowCount": table_counts.get(t["id"], 0)} for t in SCHEMA_TABLES
            ]

            return {
                "projects": projects,
                "counts": counts,
                "topIntents": top_intents,
                "schemaGraph": {"nodes": schema_nodes, "edges": SCHEMA_EDGES},
            }

    @staticmethod
    def _people_filters(
        project_id: Optional[str],
        q: Optional[str],
    ) -> tuple[str, list[Any]]:
        filters = ["1=1"]
        params: list[Any] = []
        if project_id:
            filters.append("p.project_id = %s")
            params.append(project_id)
        if q:
            like = f"%{q.strip()}%"
            filters.append(
                "(p.name ILIKE %s OR EXISTS (SELECT 1 FROM canonical.platform_identities pi2 "
                "WHERE pi2.person_id = p.id AND (pi2.display_name ILIKE %s OR pi2.vanity_name ILIKE %s OR pi2.profile_url ILIKE %s)))"
            )
            params.extend([like, like, like, like])
        return " AND ".join(filters), params

    def count_people(
        self,
        *,
        project_id: Optional[str] = None,
        q: Optional[str] = None,
    ) -> int:
        where_sql, params = self._people_filters(project_id, q)
        with self._cursor() as cur:
            cur.execute(
                f"SELECT COUNT(*) AS cnt FROM canonical.people p WHERE {where_sql}",
                params,
            )
            row = cur.fetchone()
            return int(row["cnt"]) if row else 0

    def list_people(
        self,
        *,
        project_id: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        where_sql, params = self._people_filters(project_id, q)
        params.extend([limit, offset])
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    p.id,
                    p.project_id,
                    p.name,
                    COUNT(DISTINCT pi.id) AS identity_count,
                    MAX(pi.profile_url) AS primary_profile_url,
                    MAX(pi.vanity_name) AS primary_vanity_name,
                    BOOL_OR(pc.id IS NOT NULL) AS is_account_owner,
                    COUNT(DISTINCT cp.conversation_id) AS conversation_count,
                    COUNT(DISTINCT mn.id) AS mention_count,
                    COUNT(DISTINCT n.id) AS notification_actor_count
                FROM canonical.people p
                LEFT JOIN canonical.platform_identities pi ON pi.person_id = p.id
                LEFT JOIN canonical.platform_connections pc ON pc.account_identity_id = pi.id
                LEFT JOIN canonical.conversation_participants cp ON cp.platform_identity_id = pi.id
                LEFT JOIN canonical.mentions mn ON mn.mentioned_identity_id = pi.id
                LEFT JOIN canonical.notifications n ON n.actor_identity_id = pi.id
                WHERE {where_sql}
                GROUP BY p.id, p.project_id, p.name
                ORDER BY conversation_count DESC, mention_count DESC, p.name ASC
                LIMIT %s OFFSET %s
                """,
                params,
            )
            return _json_safe(cur.fetchall())

    @staticmethod
    def _identities_filters(
        project_id: Optional[str],
        identity_type: Optional[str],
        q: Optional[str],
    ) -> tuple[str, list[Any]]:
        filters = ["1=1"]
        params: list[Any] = []
        if project_id:
            filters.append("pi.project_id = %s")
            params.append(project_id)
        if identity_type:
            filters.append("pi.identity_type = %s")
            params.append(identity_type)
        if q:
            like = f"%{q.strip()}%"
            filters.append(
                "(pi.display_name ILIKE %s OR pi.vanity_name ILIKE %s OR pi.profile_url ILIKE %s OR pi.username ILIKE %s)"
            )
            params.extend([like, like, like, like])
        return " AND ".join(filters), params

    def count_identities(
        self,
        *,
        project_id: Optional[str] = None,
        identity_type: Optional[str] = None,
        q: Optional[str] = None,
    ) -> int:
        where_sql, params = self._identities_filters(project_id, identity_type, q)
        with self._cursor() as cur:
            cur.execute(
                f"SELECT COUNT(*) AS cnt FROM canonical.platform_identities pi WHERE {where_sql}",
                params,
            )
            row = cur.fetchone()
            return int(row["cnt"]) if row else 0

    def list_identities(
        self,
        *,
        project_id: Optional[str] = None,
        identity_type: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        where_sql, params = self._identities_filters(project_id, identity_type, q)
        params.extend([limit, offset])
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    pi.id,
                    pi.project_id,
                    pi.platform_id,
                    pi.person_id,
                    p.name AS person_name,
                    pi.identity_type,
                    pi.username,
                    pi.vanity_name,
                    pi.display_name,
                    pi.profile_url,
                    EXISTS (SELECT 1 FROM canonical.platform_connections pc WHERE pc.account_identity_id = pi.id) AS is_account_owner
                FROM canonical.platform_identities pi
                LEFT JOIN canonical.people p ON p.id = pi.person_id
                WHERE {where_sql}
                ORDER BY pi.identity_type ASC, COALESCE(pi.display_name, pi.vanity_name, pi.id) ASC
                LIMIT %s OFFSET %s
                """,
                params,
            )
            return _json_safe(cur.fetchall())

    def get_person_detail(self, person_id: str) -> Optional[dict[str, Any]]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT id, project_id, name FROM canonical.people WHERE id = %s",
                (person_id,),
            )
            person = cur.fetchone()
            if person is None:
                return None

            cur.execute(
                """
                SELECT pi.*, EXISTS (
                    SELECT 1 FROM canonical.platform_connections pc WHERE pc.account_identity_id = pi.id
                ) AS is_account_owner
                FROM canonical.platform_identities pi
                WHERE pi.person_id = %s
                ORDER BY pi.id ASC
                """,
                (person_id,),
            )
            identities = cur.fetchall()
            identity_ids = [r["id"] for r in identities]

            conversations: list[dict[str, Any]] = []
            mentions: list[dict[str, Any]] = []
            notifications: list[dict[str, Any]] = []
            if identity_ids:
                cur.execute(
                    """
                    SELECT DISTINCT
                        c.id, c.project_id, c.subject,
                        COALESCE(c.conversation_type, 'direct_message') AS conversation_type,
                        c.updated_at,
                        ca.action_owner, ca.action_status, COALESCE(ca.is_spam, FALSE) AS is_spam
                    FROM canonical.conversation_participants cp
                    JOIN canonical.conversations c ON c.id = cp.conversation_id
                    LEFT JOIN enrichment.conversation_assessments ca ON ca.conversation_id = c.id
                    WHERE cp.platform_identity_id = ANY(%s)
                    ORDER BY c.updated_at DESC
                    LIMIT 100
                    """,
                    (identity_ids,),
                )
                conversations = cur.fetchall()

                cur.execute(
                    """
                    SELECT
                        mn.id, mn.mention_text, mn.is_explicit_link, mn.created_at,
                        m.id AS message_id, m.conversation_id, LEFT(m.content, 160) AS content_preview,
                        c.subject AS conversation_subject,
                        COALESCE(c.conversation_type, 'direct_message') AS conversation_type
                    FROM canonical.mentions mn
                    JOIN canonical.messages m ON m.id = mn.message_id
                    LEFT JOIN canonical.conversations c ON c.id = m.conversation_id
                    WHERE mn.mentioned_identity_id = ANY(%s)
                    ORDER BY mn.created_at DESC
                    LIMIT 100
                    """,
                    (identity_ids,),
                )
                mentions = cur.fetchall()

                cur.execute(
                    """
                    SELECT
                        n.id, n.type, n.summary, n.related_object_type, n.related_object_id,
                        n.created_at, n.read_at,
                        CASE WHEN n.actor_identity_id = ANY(%s) THEN 'actor' ELSE 'recipient' END AS role
                    FROM canonical.notifications n
                    WHERE n.actor_identity_id = ANY(%s) OR n.recipient_identity_id = ANY(%s)
                    ORDER BY n.created_at DESC
                    LIMIT 100
                    """,
                    (identity_ids, identity_ids, identity_ids),
                )
                notifications = cur.fetchall()

            nodes: list[dict[str, Any]] = [
                {"id": f"person:{person['id']}", "kind": "person", "label": person["name"], "entityId": person["id"]}
            ]
            edges: list[dict[str, str]] = []
            for ident in identities:
                nid = f"identity:{ident['id']}"
                nodes.append({
                    "id": nid,
                    "kind": "identity",
                    "label": ident.get("display_name") or ident.get("vanity_name") or ident["id"],
                    "sublabel": ident.get("identity_type"),
                    "entityId": ident["id"],
                })
                edges.append({"from": nid, "to": f"person:{person['id']}", "label": "person_id"})
            for conv in conversations[:12]:
                cid = f"conv:{conv['id']}"
                nodes.append({
                    "id": cid,
                    "kind": "conversation",
                    "label": conv.get("subject") or conv["id"][:12],
                    "sublabel": conv.get("conversation_type"),
                    "entityId": conv["id"],
                })
                edges.append({"from": cid, "to": f"person:{person['id']}", "label": "participant"})
            for mn in mentions[:10]:
                if mn.get("conversation_id"):
                    cid = f"conv:{mn['conversation_id']}"
                    if not any(n["id"] == cid for n in nodes):
                        nodes.append({
                            "id": cid,
                            "kind": "conversation",
                            "label": mn.get("conversation_subject") or mn["conversation_id"][:12],
                            "sublabel": mn.get("conversation_type"),
                            "entityId": mn["conversation_id"],
                        })
                    edges.append({"from": cid, "to": f"person:{person['id']}", "label": "@mentioned"})
            for nf in notifications[:10]:
                nf_id = f"notif:{nf['id']}"
                nodes.append({
                    "id": nf_id,
                    "kind": "notification",
                    "label": f"{nf['type']}: {(nf.get('summary') or '')[:32]}",
                    "entityId": nf["id"],
                })
                edges.append({"from": nf_id, "to": f"person:{person['id']}", "label": nf["role"]})

            return _json_safe({
                "person": person,
                "identities": identities,
                "conversations": conversations,
                "mentions": mentions,
                "notifications": notifications,
                "graph": {"nodes": nodes, "edges": edges},
            })

    def get_identity_detail(self, identity_id: str) -> Optional[dict[str, Any]]:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT pi.*, p.name AS person_name
                FROM canonical.platform_identities pi
                LEFT JOIN canonical.people p ON p.id = pi.person_id
                WHERE pi.id = %s
                """,
                (identity_id,),
            )
            ident = cur.fetchone()
            if ident is None:
                return None
            cur.execute(
                """
                SELECT mn.id, mn.mention_text, m.conversation_id, LEFT(m.content, 160) AS content_preview,
                       c.subject AS conversation_subject
                FROM canonical.mentions mn
                JOIN canonical.messages m ON m.id = mn.message_id
                LEFT JOIN canonical.conversations c ON c.id = m.conversation_id
                WHERE mn.mentioned_identity_id = %s
                ORDER BY mn.created_at DESC
                LIMIT 100
                """,
                (identity_id,),
            )
            mentions = cur.fetchall()
            return _json_safe({"identity": ident, "mentions": mentions})

    @staticmethod
    def _conversations_filters(
        project_id: Optional[str],
        conversation_type: Optional[str],
        has_messages: Optional[str],
        q: Optional[str],
        intent_id: Optional[str],
        action_status: Optional[str],
        spam: Optional[str],
    ) -> tuple[str, list[Any]]:
        filters = ["1=1"]
        params: list[Any] = []
        if project_id:
            filters.append("c.project_id = %s")
            params.append(project_id)
        if conversation_type:
            filters.append("COALESCE(c.conversation_type, 'direct_message') = %s")
            params.append(conversation_type)
        if has_messages == "with_messages":
            filters.append("EXISTS (SELECT 1 FROM canonical.messages hm WHERE hm.conversation_id = c.id)")
        elif has_messages == "empty":
            filters.append("NOT EXISTS (SELECT 1 FROM canonical.messages hm WHERE hm.conversation_id = c.id)")
        if q:
            like = f"%{q.strip()}%"
            filters.append(
                "(c.subject ILIKE %s OR EXISTS (SELECT 1 FROM canonical.messages mq WHERE mq.conversation_id = c.id AND mq.content ILIKE %s))"
            )
            params.extend([like, like])
        if intent_id:
            filters.append(
                "EXISTS (SELECT 1 FROM enrichment.conversation_intents ci2 WHERE ci2.conversation_id = c.id AND ci2.intent_id = %s)"
            )
            params.append(intent_id)
        if action_status:
            filters.append("ca.action_status = %s")
            params.append(action_status)
        if spam == "only":
            filters.append("COALESCE(ca.is_spam, FALSE) = TRUE")
        elif spam == "exclude":
            filters.append("COALESCE(ca.is_spam, FALSE) = FALSE")
        return " AND ".join(filters), params

    def count_conversations(
        self,
        *,
        project_id: Optional[str] = None,
        conversation_type: Optional[str] = None,
        has_messages: Optional[str] = None,
        q: Optional[str] = None,
        intent_id: Optional[str] = None,
        action_status: Optional[str] = None,
        spam: Optional[str] = None,
    ) -> int:
        where_sql, params = self._conversations_filters(
            project_id, conversation_type, has_messages, q, intent_id, action_status, spam
        )
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT COUNT(*) AS cnt
                FROM canonical.conversations c
                LEFT JOIN enrichment.conversation_assessments ca ON ca.conversation_id = c.id
                WHERE {where_sql}
                """,
                params,
            )
            row = cur.fetchone()
            return int(row["cnt"]) if row else 0

    def list_conversations(
        self,
        *,
        project_id: Optional[str] = None,
        conversation_type: Optional[str] = None,
        has_messages: Optional[str] = None,
        q: Optional[str] = None,
        intent_id: Optional[str] = None,
        action_status: Optional[str] = None,
        spam: Optional[str] = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        where_sql, params = self._conversations_filters(
            project_id, conversation_type, has_messages, q, intent_id, action_status, spam
        )
        params.extend([limit, offset])
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    c.id,
                    c.project_id,
                    c.platform_id,
                    c.subject,
                    COALESCE(c.conversation_type, 'direct_message') AS conversation_type,
                    c.source_url,
                    c.revision,
                    c.updated_at,
                    COALESCE(msg_agg.message_count, 0) AS message_count,
                    msg_agg.latest_message_at,
                    COALESCE(ca.is_spam, FALSE) AS is_spam,
                    ca.action_owner,
                    ca.action_status,
                    ca.action_summary,
                    ARRAY_REMOVE(ARRAY_AGG(DISTINCT ci.intent_id), NULL) AS intent_ids
                FROM canonical.conversations c
                LEFT JOIN (
                    SELECT conversation_id, COUNT(*) AS message_count, MAX(created_at) AS latest_message_at
                    FROM canonical.messages
                    GROUP BY conversation_id
                ) msg_agg ON msg_agg.conversation_id = c.id
                LEFT JOIN enrichment.conversation_assessments ca ON ca.conversation_id = c.id
                LEFT JOIN enrichment.conversation_intents ci ON ci.conversation_id = c.id
                WHERE {where_sql}
                GROUP BY c.id, c.project_id, c.platform_id, c.subject, c.conversation_type, c.source_url,
                         c.revision, c.updated_at, msg_agg.message_count, msg_agg.latest_message_at,
                         ca.is_spam, ca.action_owner, ca.action_status, ca.action_summary
                ORDER BY msg_agg.latest_message_at DESC NULLS LAST, msg_agg.message_count DESC NULLS LAST, c.updated_at DESC, c.id ASC
                LIMIT %s OFFSET %s
                """,
                params,
            )
            return _json_safe(cur.fetchall())

    def get_conversation_detail(self, conversation_id: str) -> Optional[dict[str, Any]]:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT
                    id, project_id, platform_id, subject,
                    COALESCE(conversation_type, 'direct_message') AS conversation_type,
                    source_url, revision, created_at, updated_at
                FROM canonical.conversations
                WHERE id = %s
                """,
                (conversation_id,),
            )
            conv = cur.fetchone()
            if conv is None:
                return None

            cur.execute(
                """
                SELECT
                    pi.id AS identity_id, pi.person_id, p.name AS person_name,
                    pi.identity_type, pi.display_name, pi.vanity_name, pi.profile_url,
                    EXISTS (SELECT 1 FROM canonical.platform_connections pc WHERE pc.account_identity_id = pi.id) AS is_account_owner
                FROM canonical.conversation_participants cp
                JOIN canonical.platform_identities pi ON pi.id = cp.platform_identity_id
                LEFT JOIN canonical.people p ON p.id = pi.person_id
                WHERE cp.conversation_id = %s
                ORDER BY is_account_owner DESC, COALESCE(p.name, pi.display_name, pi.id) ASC
                """,
                (conversation_id,),
            )
            participants = cur.fetchall()

            cur.execute(
                """
                SELECT
                    m.id, m.type, m.content, m.parent_message_id, m.relative_timestamp,
                    m.created_at, m.author_identity_id,
                    pi.person_id AS author_person_id,
                    COALESCE(p.name, pi.display_name, pi.vanity_name) AS author_name,
                    pi.profile_url AS author_profile_url
                FROM canonical.messages m
                LEFT JOIN canonical.platform_identities pi ON pi.id = m.author_identity_id
                LEFT JOIN canonical.people p ON p.id = pi.person_id
                WHERE m.conversation_id = %s
                ORDER BY m.created_at ASC, m.id ASC
                """,
                (conversation_id,),
            )
            messages = cur.fetchall()

            cur.execute(
                """
                SELECT
                    mn.id, mn.message_id, mn.mention_text, mn.is_explicit_link,
                    mn.mentioned_identity_id, pi.identity_type AS mentioned_identity_type,
                    pi.person_id AS mentioned_person_id,
                    COALESCE(p.name, pi.display_name, pi.vanity_name) AS mentioned_name,
                    pi.profile_url AS mentioned_profile_url
                FROM canonical.mentions mn
                JOIN canonical.messages m ON m.id = mn.message_id
                LEFT JOIN canonical.platform_identities pi ON pi.id = mn.mentioned_identity_id
                LEFT JOIN canonical.people p ON p.id = pi.person_id
                WHERE m.conversation_id = %s
                ORDER BY mn.created_at ASC
                """,
                (conversation_id,),
            )
            mentions = cur.fetchall()

            cur.execute(
                """
                SELECT n.id, n.type, n.summary, n.created_at, n.read_at,
                       n.actor_identity_id, pi.person_id AS actor_person_id,
                       COALESCE(p.name, pi.display_name, pi.vanity_name) AS actor_name
                FROM canonical.notifications n
                LEFT JOIN canonical.platform_identities pi ON pi.id = n.actor_identity_id
                LEFT JOIN canonical.people p ON p.id = pi.person_id
                WHERE n.related_object_type = 'Conversation' AND n.related_object_id = %s
                ORDER BY n.created_at DESC
                """,
                (conversation_id,),
            )
            notifications = cur.fetchall()

            cur.execute(
                """
                SELECT ci.intent_id, i.name AS intent_name, ci.assignment_source,
                       ci.confidence, ci.evidence, ci.llm_description
                FROM enrichment.conversation_intents ci
                JOIN enrichment.intents i ON i.id = ci.intent_id
                WHERE ci.conversation_id = %s
                ORDER BY ci.confidence DESC NULLS LAST, ci.intent_id ASC
                """,
                (conversation_id,),
            )
            intents = cur.fetchall()

            cur.execute(
                "SELECT * FROM enrichment.conversation_assessments WHERE conversation_id = %s",
                (conversation_id,),
            )
            assessment = cur.fetchone()

            cur.execute(
                """
                SELECT e.id AS event_id, e.name, e.organization, ce.confidence, ce.evidence
                FROM enrichment.conversation_events ce
                JOIN enrichment.events e ON e.id = ce.event_id
                WHERE ce.conversation_id = %s
                """,
                (conversation_id,),
            )
            events = cur.fetchall()

            cur.execute(
                """
                SELECT id, draft_text, rationale, status, assignment_source, created_at
                FROM enrichment.reply_suggestions
                WHERE conversation_id = %s
                ORDER BY created_at DESC
                """,
                (conversation_id,),
            )
            reply_suggestions = cur.fetchall()

            cur.execute(
                """
                SELECT external_namespace, external_id, last_synced_at
                FROM canonical.external_references
                WHERE entity_type = 'Conversation' AND entity_id = %s AND deleted_at IS NULL
                """,
                (conversation_id,),
            )
            external_refs = cur.fetchall()

            nodes: list[dict[str, Any]] = [
                {
                    "id": f"conv:{conv['id']}",
                    "kind": "conversation",
                    "label": conv.get("subject") or conv["id"][:12],
                    "sublabel": conv["conversation_type"],
                    "entityId": conv["id"],
                }
            ]
            edges: list[dict[str, str]] = []
            for p in participants:
                target_id = f"person:{p['person_id']}" if p.get("person_id") else f"identity:{p['identity_id']}"
                if not any(n["id"] == target_id for n in nodes):
                    nodes.append({
                        "id": target_id,
                        "kind": "person" if p.get("person_id") else "identity",
                        "label": p.get("person_name") or p.get("display_name") or p.get("vanity_name") or p["identity_id"],
                        "sublabel": "owner" if p.get("is_account_owner") else "participant",
                        "entityId": p.get("person_id") or p["identity_id"],
                    })
                edges.append({"from": target_id, "to": f"conv:{conv['id']}", "label": "participant"})
            for mn in mentions:
                target_id = (
                    f"person:{mn['mentioned_person_id']}"
                    if mn.get("mentioned_person_id")
                    else f"identity:{mn['mentioned_identity_id'] or mn['id']}"
                )
                if not any(n["id"] == target_id for n in nodes):
                    nodes.append({
                        "id": target_id,
                        "kind": "person" if mn.get("mentioned_person_id") else "identity",
                        "label": mn.get("mentioned_name") or mn["mention_text"],
                        "sublabel": f"@mention ({mn.get('mentioned_identity_type') or 'unknown'})",
                        "entityId": mn.get("mentioned_person_id") or mn.get("mentioned_identity_id") or mn["id"],
                    })
                edges.append({"from": f"conv:{conv['id']}", "to": target_id, "label": "@mentions"})
            for nf in notifications:
                nf_id = f"notif:{nf['id']}"
                nodes.append({
                    "id": nf_id,
                    "kind": "notification",
                    "label": f"{nf['type']}: {nf.get('actor_name') or ''}".strip(": "),
                    "entityId": nf["id"],
                })
                edges.append({"from": nf_id, "to": f"conv:{conv['id']}", "label": "references"})
            for ci in intents:
                iid = f"intent:{ci['intent_id']}"
                nodes.append({"id": iid, "kind": "intent", "label": ci["intent_id"], "entityId": ci["intent_id"]})
                edges.append({"from": f"conv:{conv['id']}", "to": iid, "label": ci["assignment_source"]})

            return _json_safe({
                "conversation": conv,
                "participants": participants,
                "messages": messages,
                "mentions": mentions,
                "notifications": notifications,
                "intents": intents,
                "assessment": assessment,
                "events": events,
                "replySuggestions": reply_suggestions,
                "externalReferences": external_refs,
                "graph": {"nodes": nodes, "edges": edges},
            })

    @staticmethod
    def _notifications_filters(
        project_id: Optional[str],
        notification_type: Optional[str],
        read_state: Optional[str],
        q: Optional[str],
        intent_id: Optional[str],
    ) -> tuple[str, list[Any]]:
        filters = ["1=1"]
        params: list[Any] = []
        if project_id:
            filters.append("n.project_id = %s")
            params.append(project_id)
        if notification_type:
            filters.append("n.type = %s")
            params.append(notification_type)
        if read_state == "unread":
            filters.append("n.read_at IS NULL")
        elif read_state == "read":
            filters.append("n.read_at IS NOT NULL")
        if q:
            like = f"%{q.strip()}%"
            filters.append("(n.summary ILIKE %s OR pi_act.display_name ILIKE %s OR rc.subject ILIKE %s)")
            params.extend([like, like, like])
        if intent_id:
            filters.append(
                "EXISTS (SELECT 1 FROM enrichment.notification_intents ni2 WHERE ni2.notification_id = n.id AND ni2.intent_id = %s)"
            )
            params.append(intent_id)
        return " AND ".join(filters), params

    def count_notifications(
        self,
        *,
        project_id: Optional[str] = None,
        notification_type: Optional[str] = None,
        read_state: Optional[str] = None,
        q: Optional[str] = None,
        intent_id: Optional[str] = None,
    ) -> int:
        where_sql, params = self._notifications_filters(
            project_id, notification_type, read_state, q, intent_id
        )
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT COUNT(*) AS cnt
                FROM canonical.notifications n
                LEFT JOIN canonical.platform_identities pi_act ON pi_act.id = n.actor_identity_id
                LEFT JOIN canonical.conversations rc
                  ON n.related_object_type = 'Conversation' AND rc.id = n.related_object_id
                WHERE {where_sql}
                """,
                params,
            )
            row = cur.fetchone()
            return int(row["cnt"]) if row else 0

    def list_notifications(
        self,
        *,
        project_id: Optional[str] = None,
        notification_type: Optional[str] = None,
        read_state: Optional[str] = None,
        q: Optional[str] = None,
        intent_id: Optional[str] = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        where_sql, params = self._notifications_filters(
            project_id, notification_type, read_state, q, intent_id
        )
        params.extend([limit, offset])
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    n.id,
                    n.project_id,
                    n.type,
                    n.summary,
                    n.target_url,
                    n.related_object_type,
                    n.related_object_id,
                    n.relative_timestamp,
                    n.created_at,
                    n.read_at,
                    n.actor_identity_id,
                    pi_act.person_id AS actor_person_id,
                    COALESCE(p_act.name, pi_act.display_name, pi_act.vanity_name) AS actor_name,
                    rc.subject AS related_conversation_subject,
                    COALESCE(na.is_spam, FALSE) AS is_spam,
                    na.action_owner,
                    na.action_status,
                    ARRAY_REMOVE(ARRAY_AGG(DISTINCT ni.intent_id), NULL) AS intent_ids
                FROM canonical.notifications n
                LEFT JOIN canonical.platform_identities pi_act ON pi_act.id = n.actor_identity_id
                LEFT JOIN canonical.people p_act ON p_act.id = pi_act.person_id
                LEFT JOIN canonical.conversations rc
                  ON n.related_object_type = 'Conversation' AND rc.id = n.related_object_id
                LEFT JOIN enrichment.notification_assessments na ON na.notification_id = n.id
                LEFT JOIN enrichment.notification_intents ni ON ni.notification_id = n.id
                WHERE {where_sql}
                GROUP BY n.id, n.project_id, n.type, n.summary, n.target_url, n.related_object_type,
                         n.related_object_id, n.relative_timestamp, n.created_at, n.read_at,
                         n.actor_identity_id, pi_act.person_id, p_act.name, pi_act.display_name,
                         pi_act.vanity_name, rc.subject, na.is_spam, na.action_owner, na.action_status
                ORDER BY n.created_at DESC, n.id ASC
                LIMIT %s OFFSET %s
                """,
                params,
            )
            return _json_safe(cur.fetchall())

    def get_notification_detail(self, notification_id: str) -> Optional[dict[str, Any]]:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT
                    n.*,
                    pi_act.person_id AS actor_person_id,
                    COALESCE(p_act.name, pi_act.display_name, pi_act.vanity_name) AS actor_name,
                    pi_act.profile_url AS actor_profile_url,
                    pi_rec.person_id AS recipient_person_id,
                    COALESCE(p_rec.name, pi_rec.display_name, pi_rec.vanity_name) AS recipient_name
                FROM canonical.notifications n
                LEFT JOIN canonical.platform_identities pi_act ON pi_act.id = n.actor_identity_id
                LEFT JOIN canonical.people p_act ON p_act.id = pi_act.person_id
                LEFT JOIN canonical.platform_identities pi_rec ON pi_rec.id = n.recipient_identity_id
                LEFT JOIN canonical.people p_rec ON p_rec.id = pi_rec.person_id
                WHERE n.id = %s
                """,
                (notification_id,),
            )
            notif = cur.fetchone()
            if notif is None:
                return None

            cur.execute(
                """
                SELECT ni.intent_id, i.name AS intent_name, ni.assignment_source,
                       ni.confidence, ni.evidence, ni.llm_description
                FROM enrichment.notification_intents ni
                JOIN enrichment.intents i ON i.id = ni.intent_id
                WHERE ni.notification_id = %s
                ORDER BY ni.confidence DESC NULLS LAST, ni.intent_id ASC
                """,
                (notification_id,),
            )
            intents = cur.fetchall()

            cur.execute(
                "SELECT * FROM enrichment.notification_assessments WHERE notification_id = %s",
                (notification_id,),
            )
            assessment = cur.fetchone()

            linked_conv = None
            if notif.get("related_object_type") == "Conversation" and notif.get("related_object_id"):
                linked_conv = self.get_conversation_detail(notif["related_object_id"])

            nodes: list[dict[str, Any]] = [
                {
                    "id": f"notif:{notif['id']}",
                    "kind": "notification",
                    "label": f"{notif['type']}",
                    "sublabel": (notif.get("summary") or "")[:40],
                    "entityId": notif["id"],
                }
            ]
            edges: list[dict[str, str]] = []
            if notif.get("actor_identity_id"):
                aid = f"person:{notif['actor_person_id']}" if notif.get("actor_person_id") else f"identity:{notif['actor_identity_id']}"
                nodes.append({
                    "id": aid,
                    "kind": "person" if notif.get("actor_person_id") else "identity",
                    "label": notif.get("actor_name") or notif["actor_identity_id"],
                    "sublabel": "actor",
                    "entityId": notif.get("actor_person_id") or notif["actor_identity_id"],
                })
                edges.append({"from": aid, "to": f"notif:{notif['id']}", "label": "triggered"})
            if linked_conv:
                cid = f"conv:{linked_conv['conversation']['id']}"
                nodes.append({
                    "id": cid,
                    "kind": "conversation",
                    "label": linked_conv["conversation"].get("subject") or cid,
                    "sublabel": linked_conv["conversation"].get("conversation_type"),
                    "entityId": linked_conv["conversation"]["id"],
                })
                edges.append({"from": f"notif:{notif['id']}", "to": cid, "label": "references"})
                for mn in linked_conv.get("mentions") or []:
                    mid = f"person:{mn['mentioned_person_id']}" if mn.get("mentioned_person_id") else f"identity:{mn['mentioned_identity_id'] or mn['id']}"
                    if not any(n["id"] == mid for n in nodes):
                        nodes.append({
                            "id": mid,
                            "kind": "person" if mn.get("mentioned_person_id") else "identity",
                            "label": mn.get("mentioned_name") or mn["mention_text"],
                            "sublabel": f"@mention ({mn.get('mentioned_identity_type') or 'unknown'})",
                            "entityId": mn.get("mentioned_person_id") or mn.get("mentioned_identity_id") or mn["id"],
                        })
                    edges.append({"from": cid, "to": mid, "label": "@mentions"})
            for ni in intents:
                iid = f"intent:{ni['intent_id']}"
                nodes.append({"id": iid, "kind": "intent", "label": ni["intent_id"], "entityId": ni["intent_id"]})
                edges.append({"from": f"notif:{notif['id']}", "to": iid, "label": ni["assignment_source"]})

            return _json_safe({
                "notification": notif,
                "intents": intents,
                "assessment": assessment,
                "linkedConversation": linked_conv,
                "graph": {"nodes": nodes, "edges": edges},
            })

    @staticmethod
    def _mentions_filters(
        project_id: Optional[str],
        identity_type: Optional[str],
        q: Optional[str],
    ) -> tuple[str, list[Any]]:
        filters = ["1=1"]
        params: list[Any] = []
        if project_id:
            filters.append("mn.project_id = %s")
            params.append(project_id)
        if identity_type:
            filters.append("pi.identity_type = %s")
            params.append(identity_type)
        if q:
            like = f"%{q.strip()}%"
            filters.append(
                "(mn.mention_text ILIKE %s OR pi.display_name ILIKE %s OR p.name ILIKE %s OR m.content ILIKE %s)"
            )
            params.extend([like, like, like, like])
        return " AND ".join(filters), params

    def count_mentions(
        self,
        *,
        project_id: Optional[str] = None,
        identity_type: Optional[str] = None,
        q: Optional[str] = None,
    ) -> int:
        where_sql, params = self._mentions_filters(project_id, identity_type, q)
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT COUNT(*) AS cnt
                FROM canonical.mentions mn
                JOIN canonical.messages m ON m.id = mn.message_id
                LEFT JOIN canonical.platform_identities pi ON pi.id = mn.mentioned_identity_id
                LEFT JOIN canonical.people p ON p.id = pi.person_id
                WHERE {where_sql}
                """,
                params,
            )
            row = cur.fetchone()
            return int(row["cnt"]) if row else 0

    def list_mentions(
        self,
        *,
        project_id: Optional[str] = None,
        identity_type: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        where_sql, params = self._mentions_filters(project_id, identity_type, q)
        params.extend([limit, offset])
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    mn.id,
                    mn.project_id,
                    mn.mention_text,
                    mn.is_explicit_link,
                    mn.created_at,
                    mn.mentioned_identity_id,
                    pi.identity_type AS mentioned_identity_type,
                    pi.person_id AS mentioned_person_id,
                    COALESCE(p.name, pi.display_name, pi.vanity_name, mn.mention_text) AS mentioned_name,
                    pi.profile_url AS mentioned_profile_url,
                    m.id AS message_id,
                    m.conversation_id,
                    m.type AS message_type,
                    LEFT(m.content, 180) AS message_preview,
                    c.subject AS conversation_subject,
                    COALESCE(c.conversation_type, 'direct_message') AS conversation_type
                FROM canonical.mentions mn
                JOIN canonical.messages m ON m.id = mn.message_id
                LEFT JOIN canonical.conversations c ON c.id = m.conversation_id
                LEFT JOIN canonical.platform_identities pi ON pi.id = mn.mentioned_identity_id
                LEFT JOIN canonical.people p ON p.id = pi.person_id
                WHERE {where_sql}
                ORDER BY mn.created_at DESC, mn.id ASC
                LIMIT %s OFFSET %s
                """,
                params,
            )
            return _json_safe(cur.fetchall())

    def list_events(self, *, project_id: Optional[str] = None) -> list[dict[str, Any]]:
        filters = ["1=1"]
        params: list[Any] = []
        if project_id:
            filters.append("e.project_id = %s")
            params.append(project_id)
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    e.id, e.project_id, e.name, e.normalized_name, e.organization, e.location,
                    COUNT(DISTINCT ce.conversation_id) AS conversation_count,
                    ARRAY_REMOVE(ARRAY_AGG(DISTINCT ea.normalized_alias), NULL) AS aliases
                FROM enrichment.events e
                LEFT JOIN enrichment.conversation_events ce ON ce.event_id = e.id
                LEFT JOIN enrichment.event_aliases ea ON ea.event_id = e.id
                WHERE {" AND ".join(filters)}
                GROUP BY e.id, e.project_id, e.name, e.normalized_name, e.organization, e.location
                ORDER BY conversation_count DESC, e.name ASC
                LIMIT 100
                """,
                params,
            )
            return _json_safe(cur.fetchall())

    def list_captures(self, *, project_id: Optional[str] = None, limit: int = 100) -> list[dict[str, Any]]:
        filters = ["1=1"]
        params: list[Any] = []
        if project_id:
            filters.append("project_name = %s")
            params.append(project_id)
        params.append(limit)
        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT id, relative_path, project_name, source_name, status, entity_counts, updated_at
                FROM ingestor.capture_files
                WHERE {" AND ".join(filters)}
                ORDER BY updated_at DESC
                LIMIT %s
                """,
                params,
            )
            return _json_safe(cur.fetchall())
