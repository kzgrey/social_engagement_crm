from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Callable, Iterator, Optional
import uuid

from kass_canonical import (
    Conversation,
    Mention,
    Message,
    Notification,
    PlatformConnection,
    PlatformIdentity,
)
from kass_contracts import (
    CanonicalChange,
    ChangeOperation,
    canonicalize_linkedin_thread_id,
    extract_linkedin_activity_urn,
    normalize_linkedin_profile_url,
    sanitize_display_name,
    strip_volatile_notification_text,
)


_FALLBACK_SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS collector;
CREATE SCHEMA IF NOT EXISTS ingestor;
CREATE SCHEMA IF NOT EXISTS canonical;
CREATE SCHEMA IF NOT EXISTS enrichment;
CREATE SCHEMA IF NOT EXISTS publishing;

CREATE TABLE IF NOT EXISTS canonical.projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS canonical.platforms (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS canonical.people (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS canonical.platform_identities (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    platform_id TEXT NOT NULL REFERENCES canonical.platforms(id),
    person_id TEXT REFERENCES canonical.people(id),
    identity_type TEXT NOT NULL DEFAULT 'person',
    username TEXT,
    vanity_name TEXT,
    display_name TEXT,
    profile_url TEXT
);

CREATE TABLE IF NOT EXISTS canonical.platform_connections (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    platform_id TEXT NOT NULL REFERENCES canonical.platforms(id),
    account_identity_id TEXT NOT NULL REFERENCES canonical.platform_identities(id),
    credential_ref TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS canonical.conversations (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    platform_id TEXT NOT NULL REFERENCES canonical.platforms(id),
    subject TEXT,
    conversation_type TEXT NOT NULL DEFAULT 'direct_message',
    source_url TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS canonical.conversation_participants (
    conversation_id TEXT NOT NULL REFERENCES canonical.conversations(id),
    platform_identity_id TEXT NOT NULL REFERENCES canonical.platform_identities(id),
    PRIMARY KEY (conversation_id, platform_identity_id)
);

CREATE TABLE IF NOT EXISTS canonical.messages (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    conversation_id TEXT REFERENCES canonical.conversations(id),
    author_identity_id TEXT REFERENCES canonical.platform_identities(id),
    type TEXT NOT NULL,
    content TEXT NOT NULL,
    parent_message_id TEXT REFERENCES canonical.messages(id),
    relative_timestamp TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS canonical.mentions (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    message_id TEXT NOT NULL REFERENCES canonical.messages(id),
    mentioned_identity_id TEXT REFERENCES canonical.platform_identities(id),
    mention_text TEXT,
    is_explicit_link BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS canonical.notifications (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    recipient_identity_id TEXT NOT NULL REFERENCES canonical.platform_identities(id),
    actor_identity_id TEXT REFERENCES canonical.platform_identities(id),
    type TEXT NOT NULL,
    related_object_type TEXT,
    related_object_id TEXT,
    summary TEXT,
    source_url TEXT,
    target_url TEXT,
    relative_timestamp TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    read_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS canonical.external_references (
    project_id TEXT NOT NULL DEFAULT 'Default' REFERENCES canonical.projects(id),
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    platform_id TEXT NOT NULL,
    external_type TEXT NOT NULL,
    external_namespace TEXT NOT NULL,
    external_id TEXT NOT NULL,
    last_synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deleted_at TIMESTAMPTZ,
    PRIMARY KEY (project_id, platform_id, external_type, external_namespace, external_id)
);

CREATE TABLE IF NOT EXISTS canonical.canonical_changes (
    change_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default',
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    revision INTEGER NOT NULL,
    capture_id TEXT NOT NULL,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS ingestor.capture_files (
    id TEXT PRIMARY KEY,
    relative_path TEXT NOT NULL UNIQUE,
    project_name TEXT,
    source_name TEXT,
    content_sha256 TEXT NOT NULL,
    capture_id TEXT NOT NULL,
    status TEXT NOT NULL,
    entity_counts JSONB NOT NULL DEFAULT '{}'::jsonb,
    warnings JSONB NOT NULL DEFAULT '[]'::jsonb,
    error_message TEXT,
    normalizer_version TEXT NOT NULL DEFAULT '1.0',
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS ingestor.quarantined_captures (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT 'Default',
    capture_id TEXT NOT NULL,
    platform_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    source_path TEXT,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO canonical.projects (id, name)
VALUES ('Default', 'Default')
ON CONFLICT (id) DO NOTHING;

INSERT INTO canonical.platforms (id, name, type)
VALUES ('linkedin', 'LinkedIn', 'social_network')
ON CONFLICT (id) DO NOTHING;
"""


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


class PostgresCanonicalRepository:
    """PostgreSQL-backed CanonicalRepository with project-isolated ExternalReference upserts."""

    def __init__(
        self,
        database_url: str,
        *,
        connect_fn: Callable[[str], Any] | None = None,
    ) -> None:
        self.database_url = database_url
        self._connect_fn = connect_fn
        self._active_conn: Any = None
        self._tx_depth = 0
        self._known_platforms: set[str] = set()
        self._known_projects: set[str] = set()
        self._json_wrapper: Any = None
        if connect_fn is None:
            try:
                import psycopg  # type: ignore[import-not-found]
                from psycopg.rows import dict_row  # type: ignore[import-not-found]
                from psycopg.types.json import Jsonb  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "psycopg is required for PostgresCanonicalRepository. "
                    "Install with: pip install 'psycopg[binary]>=3.2'"
                ) from exc
            self._psycopg = psycopg
            self._dict_row = dict_row
            self._json_wrapper = Jsonb
        else:
            self._psycopg = None
            self._dict_row = None

    def _open_connection(self) -> Any:
        if self._connect_fn is not None:
            return self._connect_fn(self.database_url)
        return self._psycopg.connect(self.database_url, row_factory=self._dict_row)

    def _wrap_json(self, value: Any) -> Any:
        if self._json_wrapper is not None:
            return self._json_wrapper(value)
        return json.dumps(value)

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        if self._active_conn is not None:
            self._tx_depth += 1
            try:
                yield self._active_conn
            finally:
                self._tx_depth -= 1
            return

        conn = self._open_connection()
        self._active_conn = conn
        self._tx_depth = 1
        try:
            if hasattr(conn, "transaction"):
                with conn.transaction():
                    yield conn
            else:
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
        finally:
            self._active_conn = None
            self._tx_depth = 0
            conn.close()

    @contextmanager
    def _cursor(self) -> Iterator[Any]:
        with self.transaction() as conn:
            cur = conn.cursor()
            try:
                yield cur
            finally:
                close_fn = getattr(cur, "close", None)
                if callable(close_fn):
                    close_fn()

    def ensure_schema(self) -> None:
        sql_files = _find_schema_sql_files()
        scripts = (
            [p.read_text(encoding="utf-8") for p in sql_files]
            if sql_files
            else [_FALLBACK_SCHEMA_SQL]
        )
        with self.transaction() as conn:
            for script in scripts:
                conn.execute(script)
            self.reconcile_linkedin_conversation_threads()

    @staticmethod
    def _table_exists(cur: Any, qualified_name: str) -> bool:
        cur.execute("SELECT to_regclass(%s) AS reg", (qualified_name,))
        row = cur.fetchone()
        return bool(row and row.get("reg") is not None)

    def reconcile_linkedin_conversation_threads(self) -> dict[str, int]:
        """Merge duplicate LinkedIn conversation rows created by `2-<base64>` / URN vs UUID aliases."""
        now = datetime.now(timezone.utc)
        groups_reconciled = 0
        conversations_merged = 0
        messages_moved = 0

        with self._cursor() as cur:
            cur.execute(
                """
                SELECT
                    er.project_id,
                    er.entity_id,
                    er.external_namespace,
                    er.external_id,
                    c.subject,
                    c.created_at,
                    c.revision,
                    COALESCE(mc.msg_count, 0) AS msg_count
                FROM canonical.external_references er
                JOIN canonical.conversations c
                  ON c.id = er.entity_id
                LEFT JOIN (
                    SELECT conversation_id, COUNT(*) AS msg_count
                    FROM canonical.messages
                    GROUP BY conversation_id
                ) mc
                  ON mc.conversation_id = er.entity_id
                WHERE er.entity_type = 'Conversation'
                  AND er.platform_id = 'linkedin'
                  AND er.external_type = 'conversation'
                  AND er.external_namespace IN ('linkedin:thread', 'linkedin:urn')
                """
            )
            rows = cur.fetchall()
            if not rows:
                return {
                    "groups_reconciled": 0,
                    "conversations_merged": 0,
                    "messages_moved": 0,
                }

            grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for row in rows:
                canon_id = canonicalize_linkedin_thread_id(row["external_id"])
                if not canon_id:
                    continue
                grouped.setdefault((row["project_id"], canon_id), []).append(row)

            has_intents = self._table_exists(cur, "enrichment.conversation_intents")
            has_assessments = self._table_exists(cur, "enrichment.conversation_assessments")
            has_events = self._table_exists(cur, "enrichment.conversation_events")
            has_replies = self._table_exists(cur, "enrichment.reply_suggestions")
            has_entity_state = self._table_exists(cur, "enrichment.entity_state")
            has_enrichment_changes = self._table_exists(cur, "enrichment.enrichment_changes")
            has_publishing_refs = self._table_exists(cur, "publishing.publishing_references")

            for (project_id, canon_id), group_rows in grouped.items():
                distinct_entities: dict[str, dict[str, Any]] = {}
                needs_reconcile = False
                for row in group_rows:
                    if row["external_namespace"] != "linkedin:thread" or row["external_id"] != canon_id:
                        needs_reconcile = True
                    eid = row["entity_id"]
                    existing = distinct_entities.get(eid)
                    is_canon = row["external_namespace"] == "linkedin:thread" and row["external_id"] == canon_id
                    if existing is None or (is_canon and not existing["_is_canon"]):
                        distinct_entities[eid] = {**row, "_is_canon": is_canon}

                if len(distinct_entities) > 1:
                    needs_reconcile = True
                if not needs_reconcile:
                    continue

                ordered = sorted(
                    distinct_entities.values(),
                    key=lambda r: (
                        -int(r.get("msg_count") or 0),
                        0 if r["_is_canon"] else 1,
                        r.get("created_at") or now,
                        r["entity_id"],
                    ),
                )
                keeper = ordered[0]
                keeper_id = keeper["entity_id"]
                losers = ordered[1:]

                # Replace all group aliases with a single canonical ('linkedin:thread', canon_id) ref
                for row in group_rows:
                    cur.execute(
                        """
                        DELETE FROM canonical.external_references
                        WHERE project_id = %s
                          AND platform_id = 'linkedin'
                          AND external_type = 'conversation'
                          AND external_namespace = %s
                          AND external_id = %s
                        """,
                        (project_id, row["external_namespace"], row["external_id"]),
                    )

                cur.execute(
                    """
                    INSERT INTO canonical.external_references (
                        project_id, entity_type, entity_id, platform_id, external_type, external_namespace, external_id, last_synced_at
                    )
                    VALUES (%s, 'Conversation', %s, 'linkedin', 'conversation', 'linkedin:thread', %s, %s)
                    ON CONFLICT (project_id, platform_id, external_type, external_namespace, external_id)
                    DO UPDATE SET
                        entity_id = EXCLUDED.entity_id,
                        entity_type = 'Conversation',
                        last_synced_at = EXCLUDED.last_synced_at
                    """,
                    (project_id, keeper_id, canon_id, now),
                )

                best_subject = (keeper.get("subject") or "").strip() or None
                moved_for_keeper = 0

                for loser in losers:
                    loser_id = loser["entity_id"]
                    loser_msgs = int(loser.get("msg_count") or 0)
                    if not best_subject and (loser.get("subject") or "").strip():
                        best_subject = loser["subject"].strip()

                    cur.execute(
                        """
                        INSERT INTO canonical.conversation_participants (conversation_id, platform_identity_id)
                        SELECT %s, platform_identity_id
                        FROM canonical.conversation_participants
                        WHERE conversation_id = %s
                        ON CONFLICT (conversation_id, platform_identity_id) DO NOTHING
                        """,
                        (keeper_id, loser_id),
                    )
                    cur.execute(
                        "DELETE FROM canonical.conversation_participants WHERE conversation_id = %s",
                        (loser_id,),
                    )
                    cur.execute(
                        "UPDATE canonical.messages SET conversation_id = %s WHERE conversation_id = %s",
                        (keeper_id, loser_id),
                    )
                    moved_for_keeper += loser_msgs
                    messages_moved += loser_msgs

                    cur.execute(
                        """
                        UPDATE canonical.canonical_changes
                        SET entity_id = %s
                        WHERE entity_type = 'Conversation' AND entity_id = %s
                        """,
                        (keeper_id, loser_id),
                    )
                    cur.execute(
                        """
                        UPDATE canonical.external_references
                        SET entity_id = %s
                        WHERE entity_type = 'Conversation' AND entity_id = %s
                        """,
                        (keeper_id, loser_id),
                    )

                    if has_intents:
                        if loser_msgs > 0:
                            cur.execute(
                                """
                                INSERT INTO enrichment.conversation_intents (
                                    conversation_id, intent_id, assignment_source, assigned_at, confidence,
                                    evidence, project_id, input_revision, model_or_rule_version, updated_at
                                )
                                SELECT %s, intent_id, assignment_source, assigned_at, confidence,
                                       evidence, project_id, input_revision, model_or_rule_version, updated_at
                                FROM enrichment.conversation_intents
                                WHERE conversation_id = %s
                                ON CONFLICT (conversation_id, intent_id) DO NOTHING
                                """,
                                (keeper_id, loser_id),
                            )
                        cur.execute(
                            "DELETE FROM enrichment.conversation_intents WHERE conversation_id = %s",
                            (loser_id,),
                        )

                    if has_assessments:
                        if loser_msgs > 0:
                            cur.execute(
                                """
                                INSERT INTO enrichment.conversation_assessments (
                                    conversation_id, project_id, is_spam, spam_confidence, spam_reason,
                                    spam_assignment_source, input_revision, model_or_rule_version, assessed_at, updated_at
                                )
                                SELECT %s, project_id, is_spam, spam_confidence, spam_reason,
                                       spam_assignment_source, input_revision, model_or_rule_version, assessed_at, updated_at
                                FROM enrichment.conversation_assessments
                                WHERE conversation_id = %s
                                ON CONFLICT (conversation_id) DO NOTHING
                                """,
                                (keeper_id, loser_id),
                            )
                        cur.execute(
                            "DELETE FROM enrichment.conversation_assessments WHERE conversation_id = %s",
                            (loser_id,),
                        )

                    if has_events:
                        if loser_msgs > 0:
                            cur.execute(
                                """
                                INSERT INTO enrichment.conversation_events (
                                    conversation_id, event_id, project_id, assignment_source, confidence,
                                    evidence, input_revision, model_or_rule_version, assigned_at
                                )
                                SELECT %s, event_id, project_id, assignment_source, confidence,
                                       evidence, input_revision, model_or_rule_version, assigned_at
                                FROM enrichment.conversation_events
                                WHERE conversation_id = %s
                                ON CONFLICT (conversation_id, event_id) DO NOTHING
                                """,
                                (keeper_id, loser_id),
                            )
                        cur.execute(
                            "DELETE FROM enrichment.conversation_events WHERE conversation_id = %s",
                            (loser_id,),
                        )

                    if has_replies:
                        if loser_msgs > 0:
                            cur.execute(
                                "UPDATE enrichment.reply_suggestions SET conversation_id = %s WHERE conversation_id = %s",
                                (keeper_id, loser_id),
                            )
                        else:
                            cur.execute(
                                "DELETE FROM enrichment.reply_suggestions WHERE conversation_id = %s",
                                (loser_id,),
                            )

                    if has_entity_state:
                        cur.execute(
                            "DELETE FROM enrichment.entity_state WHERE entity_type = 'Conversation' AND entity_id = %s",
                            (loser_id,),
                        )

                    if has_enrichment_changes:
                        cur.execute(
                            "UPDATE enrichment.enrichment_changes SET entity_id = %s WHERE entity_type = 'Conversation' AND entity_id = %s",
                            (keeper_id, loser_id),
                        )

                    if has_publishing_refs:
                        cur.execute(
                            """
                            DELETE FROM publishing.publishing_references p
                            WHERE p.entity_type = 'Conversation'
                              AND p.entity_id = %s
                              AND EXISTS (
                                  SELECT 1 FROM publishing.publishing_references k
                                  WHERE k.destination_connection_id = p.destination_connection_id
                                    AND k.entity_type = 'Conversation'
                                    AND k.entity_id = %s
                              )
                            """,
                            (loser_id, keeper_id),
                        )
                        cur.execute(
                            "UPDATE publishing.publishing_references SET entity_id = %s WHERE entity_type = 'Conversation' AND entity_id = %s",
                            (keeper_id, loser_id),
                        )

                    cur.execute("DELETE FROM canonical.conversations WHERE id = %s", (loser_id,))
                    conversations_merged += 1

                if best_subject != keeper.get("subject") or moved_for_keeper > 0:
                    cur.execute(
                        """
                        UPDATE canonical.conversations
                        SET subject = %s,
                            revision = revision + %s,
                            updated_at = %s
                        WHERE id = %s
                        """,
                        (best_subject, 1 if moved_for_keeper > 0 else 0, now, keeper_id),
                    )

                groups_reconciled += 1

        return {
            "groups_reconciled": groups_reconciled,
            "conversations_merged": conversations_merged,
            "messages_moved": messages_moved,
        }

    def ping(self) -> bool:
        with self._cursor() as cur:
            cur.execute("SELECT 1 AS ok")
            row = cur.fetchone()
            return bool(row)

    def _ensure_platform(self, cur: Any, platform_id: str) -> None:
        if platform_id in self._known_platforms:
            return
        cur.execute(
            """
            INSERT INTO canonical.platforms (id, name, type)
            VALUES (%s, %s, %s)
            ON CONFLICT (id) DO NOTHING
            """,
            (platform_id, platform_id.capitalize(), "social_network"),
        )
        self._known_platforms.add(platform_id)

    def _ensure_project(self, cur: Any, project_id: str) -> None:
        clean = (project_id or "Default").strip() or "Default"
        if clean in self._known_projects:
            return
        cur.execute(
            """
            INSERT INTO canonical.projects (id, name)
            VALUES (%s, %s)
            ON CONFLICT (id) DO NOTHING
            """,
            (clean, clean),
        )
        self._known_projects.add(clean)

    def _get_external_ref(
        self,
        cur: Any,
        *,
        project_id: str,
        platform_id: str,
        external_type: str,
        external_namespace: str,
        external_id: str,
    ) -> dict[str, Any] | None:
        cur.execute(
            """
            SELECT project_id, entity_type, entity_id, platform_id, external_type, external_namespace, external_id, last_synced_at
            FROM canonical.external_references
            WHERE project_id = %s
              AND platform_id = %s
              AND external_type = %s
              AND external_namespace = %s
              AND external_id = %s
            FOR UPDATE
            """,
            (project_id, platform_id, external_type, external_namespace, external_id),
        )
        return cur.fetchone()

    def _insert_external_ref(
        self,
        cur: Any,
        *,
        project_id: str,
        entity_type: str,
        entity_id: str,
        platform_id: str,
        external_type: str,
        external_namespace: str,
        external_id: str,
        synced_at: datetime,
    ) -> None:
        cur.execute(
            """
            INSERT INTO canonical.external_references (
                project_id, entity_type, entity_id, platform_id, external_type, external_namespace, external_id, last_synced_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                project_id,
                entity_type,
                entity_id,
                platform_id,
                external_type,
                external_namespace,
                external_id,
                synced_at,
            ),
        )

    def _touch_external_ref(
        self,
        cur: Any,
        *,
        project_id: str,
        platform_id: str,
        external_type: str,
        external_namespace: str,
        external_id: str,
        synced_at: datetime,
    ) -> None:
        cur.execute(
            """
            UPDATE canonical.external_references
            SET last_synced_at = %s
            WHERE project_id = %s
              AND platform_id = %s
              AND external_type = %s
              AND external_namespace = %s
              AND external_id = %s
            """,
            (synced_at, project_id, platform_id, external_type, external_namespace, external_id),
        )

    def quarantine(
        self,
        capture_id: str,
        reason: str,
        *,
        platform_id: str = "unknown",
        source_path: Optional[str] = None,
        payload: dict[str, Any] | None = None,
        project_id: str = "Default",
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO ingestor.quarantined_captures (
                    id, project_id, capture_id, platform_id, reason, source_path, payload
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    str(uuid.uuid4()),
                    project_id,
                    capture_id,
                    platform_id,
                    reason,
                    source_path,
                    self._wrap_json(payload or {}),
                ),
            )

    def upsert_identity(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        display_name: Optional[str],
        identity_type: str = "person",
        vanity_name: Optional[str] = None,
        profile_url: Optional[str] = None,
        username: Optional[str] = None,
        project_id: str = "Default",
    ) -> PlatformIdentity:
        now = datetime.now(timezone.utc)
        display_name = sanitize_display_name(display_name)
        profile_url = normalize_linkedin_profile_url(profile_url) or profile_url
        with self._cursor() as cur:
            self._ensure_project(cur, project_id)
            self._ensure_platform(cur, platform_id)
            ref = self._get_external_ref(
                cur,
                project_id=project_id,
                platform_id=platform_id,
                external_type="identity",
                external_namespace=external_namespace,
                external_id=external_id,
            )
            if ref is None:
                identity = PlatformIdentity(
                    platform_id=platform_id,
                    person_id=None,
                    username=username,
                    vanity_name=vanity_name,
                    display_name=display_name,
                    profile_url=profile_url,
                    identity_type=identity_type,
                    project_id=project_id,
                )
                cur.execute(
                    """
                    INSERT INTO canonical.platform_identities (
                        id, project_id, platform_id, person_id, identity_type, username, vanity_name, display_name, profile_url
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        identity.id,
                        project_id,
                        identity.platform_id,
                        identity.person_id,
                        identity.identity_type,
                        identity.username,
                        identity.vanity_name,
                        identity.display_name,
                        identity.profile_url,
                    ),
                )
                self._insert_external_ref(
                    cur,
                    project_id=project_id,
                    entity_type="PlatformIdentity",
                    entity_id=identity.id,
                    platform_id=platform_id,
                    external_type="identity",
                    external_namespace=external_namespace,
                    external_id=external_id,
                    synced_at=now,
                )
                return identity

            self._touch_external_ref(
                cur,
                project_id=project_id,
                platform_id=platform_id,
                external_type="identity",
                external_namespace=external_namespace,
                external_id=external_id,
                synced_at=now,
            )
            cur.execute(
                """
                SELECT id, project_id, platform_id, person_id, identity_type, username, vanity_name, display_name, profile_url
                FROM canonical.platform_identities
                WHERE id = %s
                """,
                (ref["entity_id"],),
            )
            row = cur.fetchone()
            assert row is not None
            next_display = (
                display_name
                if display_name is not None
                else sanitize_display_name(row["display_name"])
            )
            next_vanity = vanity_name if vanity_name is not None else row["vanity_name"]
            next_profile = (
                profile_url
                if profile_url is not None
                else (normalize_linkedin_profile_url(row["profile_url"]) or row["profile_url"])
            )
            next_username = username if username is not None else row["username"]
            next_type = (
                identity_type
                if (row["identity_type"] == "unknown" and identity_type != "unknown")
                else row["identity_type"]
            )
            if (
                next_display != row["display_name"]
                or next_vanity != row["vanity_name"]
                or next_profile != row["profile_url"]
                or next_username != row["username"]
                or next_type != row["identity_type"]
            ):
                cur.execute(
                    """
                    UPDATE canonical.platform_identities
                    SET display_name = %s,
                        vanity_name = %s,
                        profile_url = %s,
                        username = %s,
                        identity_type = %s
                    WHERE id = %s
                    """,
                    (
                        next_display,
                        next_vanity,
                        next_profile,
                        next_username,
                        next_type,
                        row["id"],
                    ),
                )
            return PlatformIdentity(
                id=row["id"],
                project_id=row["project_id"],
                platform_id=row["platform_id"],
                person_id=row["person_id"],
                identity_type=next_type,
                username=next_username,
                vanity_name=next_vanity,
                display_name=next_display,
                profile_url=next_profile,
            )

    def upsert_connection(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        account_identity_id: str,
        project_id: str = "Default",
    ) -> PlatformConnection:
        now = datetime.now(timezone.utc)
        with self._cursor() as cur:
            self._ensure_project(cur, project_id)
            self._ensure_platform(cur, platform_id)
            ref = self._get_external_ref(
                cur,
                project_id=project_id,
                platform_id=platform_id,
                external_type="connection",
                external_namespace=external_namespace,
                external_id=external_id,
            )
            if ref is None:
                conn_obj = PlatformConnection(
                    platform_id=platform_id,
                    account_identity_id=account_identity_id,
                    credential_ref="",
                    project_id=project_id,
                )
                cur.execute(
                    """
                    INSERT INTO canonical.platform_connections (
                        id, project_id, platform_id, account_identity_id, credential_ref
                    )
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (
                        conn_obj.id,
                        project_id,
                        conn_obj.platform_id,
                        conn_obj.account_identity_id,
                        conn_obj.credential_ref,
                    ),
                )
                self._insert_external_ref(
                    cur,
                    project_id=project_id,
                    entity_type="PlatformConnection",
                    entity_id=conn_obj.id,
                    platform_id=platform_id,
                    external_type="connection",
                    external_namespace=external_namespace,
                    external_id=external_id,
                    synced_at=now,
                )
                return conn_obj

            self._touch_external_ref(
                cur,
                project_id=project_id,
                platform_id=platform_id,
                external_type="connection",
                external_namespace=external_namespace,
                external_id=external_id,
                synced_at=now,
            )
            cur.execute(
                """
                SELECT id, project_id, platform_id, account_identity_id, credential_ref
                FROM canonical.platform_connections
                WHERE id = %s
                """,
                (ref["entity_id"],),
            )
            row = cur.fetchone()
            assert row is not None
            if row["account_identity_id"] != account_identity_id:
                cur.execute(
                    """
                    SELECT id, person_id
                    FROM canonical.platform_identities
                    WHERE id = ANY(%s)
                    """,
                    ([row["account_identity_id"], account_identity_id],),
                )
                id_rows = cur.fetchall()
                known_pid = next((r["person_id"] for r in id_rows if r.get("person_id")), None)
                if known_pid is not None:
                    cur.execute(
                        """
                        UPDATE canonical.platform_identities
                        SET person_id = %s
                        WHERE id = ANY(%s) AND person_id IS NULL
                        """,
                        (known_pid, [row["account_identity_id"], account_identity_id]),
                    )
            return PlatformConnection(
                id=row["id"],
                project_id=row["project_id"],
                platform_id=row["platform_id"],
                account_identity_id=row["account_identity_id"],
                credential_ref=row["credential_ref"],
            )

    def upsert_conversation(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        subject: Optional[str],
        capture_id: str,
        conversation_type: str = "direct_message",
        source_url: Optional[str] = None,
        project_id: str = "Default",
    ) -> tuple[Conversation, Optional[CanonicalChange]]:
        now = datetime.now(timezone.utc)
        with self._cursor() as cur:
            self._ensure_project(cur, project_id)
            self._ensure_platform(cur, platform_id)
            ref = self._get_external_ref(
                cur,
                project_id=project_id,
                platform_id=platform_id,
                external_type="conversation",
                external_namespace=external_namespace,
                external_id=external_id,
            )
            if ref is None:
                conv = Conversation(
                    platform_id=platform_id,
                    subject=subject,
                    conversation_type=conversation_type,
                    source_url=source_url,
                    created_at=now,
                    updated_at=now,
                    project_id=project_id,
                )
                cur.execute(
                    """
                    INSERT INTO canonical.conversations (
                        id, project_id, platform_id, subject, conversation_type, source_url, revision, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        conv.id,
                        project_id,
                        conv.platform_id,
                        conv.subject,
                        conv.conversation_type,
                        conv.source_url,
                        conv.revision,
                        now,
                        now,
                    ),
                )
                self._insert_external_ref(
                    cur,
                    project_id=project_id,
                    entity_type="Conversation",
                    entity_id=conv.id,
                    platform_id=platform_id,
                    external_type="conversation",
                    external_namespace=external_namespace,
                    external_id=external_id,
                    synced_at=now,
                )
                return conv, CanonicalChange(
                    entity_type="Conversation",
                    entity_id=conv.id,
                    operation=ChangeOperation.CREATE,
                    revision=conv.revision,
                    capture_id=capture_id,
                    project_id=project_id,
                )

            self._touch_external_ref(
                cur,
                project_id=project_id,
                platform_id=platform_id,
                external_type="conversation",
                external_namespace=external_namespace,
                external_id=external_id,
                synced_at=now,
            )
            cur.execute(
                """
                SELECT id, project_id, platform_id, subject, conversation_type, source_url, revision, created_at, updated_at
                FROM canonical.conversations
                WHERE id = %s
                """,
                (ref["entity_id"],),
            )
            row = cur.fetchone()
            assert row is not None
            conv = Conversation(
                id=row["id"],
                project_id=row["project_id"],
                platform_id=row["platform_id"],
                subject=row["subject"],
                conversation_type=row.get("conversation_type") or "direct_message",
                source_url=row.get("source_url"),
                revision=row["revision"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            next_subject = subject if subject is not None else conv.subject
            next_type = conversation_type or conv.conversation_type
            next_url = source_url if source_url is not None else conv.source_url
            if (
                conv.subject == next_subject
                and conv.conversation_type == next_type
                and conv.source_url == next_url
            ):
                return conv, None

            conv.subject = next_subject
            conv.conversation_type = next_type
            conv.source_url = next_url
            conv.updated_at = now
            conv.revision += 1
            cur.execute(
                """
                UPDATE canonical.conversations
                SET subject = %s, conversation_type = %s, source_url = %s, revision = %s, updated_at = %s
                WHERE id = %s
                """,
                (conv.subject, conv.conversation_type, conv.source_url, conv.revision, now, conv.id),
            )
            return conv, CanonicalChange(
                entity_type="Conversation",
                entity_id=conv.id,
                operation=ChangeOperation.UPDATE,
                revision=conv.revision,
                capture_id=capture_id,
                project_id=project_id,
            )

    def find_conversation_id_by_external_key(
        self,
        *,
        platform_id: str,
        external_id: str,
        project_id: str = "Default",
    ) -> Optional[str]:
        if not external_id:
            return None
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT entity_id
                FROM canonical.external_references
                WHERE project_id = %s
                  AND platform_id = %s
                  AND external_type = 'conversation'
                  AND external_id = %s
                  AND deleted_at IS NULL
                ORDER BY last_synced_at DESC
                LIMIT 1
                """,
                (project_id, platform_id, external_id),
            )
            row = cur.fetchone()
            return str(row["entity_id"]) if row else None

    def link_notifications_to_conversation(
        self,
        *,
        conversation_id: str,
        external_keys: list[str],
        project_id: str = "Default",
    ) -> int:
        keys = [k for k in external_keys if k]
        if not keys:
            return 0
        with self._cursor() as cur:
            cur.execute(
                """
                UPDATE canonical.notifications
                SET related_object_id = %s,
                    revision = revision + 1,
                    updated_at = NOW()
                WHERE project_id = %s
                  AND related_object_type = 'Conversation'
                  AND related_object_id = ANY(%s)
                  AND related_object_id IS DISTINCT FROM %s
                """,
                (conversation_id, project_id, keys, conversation_id),
            )
            return int(getattr(cur, "rowcount", 0) or 0)

    def upsert_participant(self, conversation_id: str, platform_identity_id: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO canonical.conversation_participants (conversation_id, platform_identity_id)
                VALUES (%s, %s)
                ON CONFLICT (conversation_id, platform_identity_id) DO NOTHING
                """,
                (conversation_id, platform_identity_id),
            )

    def upsert_message(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        conversation_id: str,
        author_identity_id: Optional[str],
        message_type: str,
        content: str,
        capture_id: str,
        created_at: Optional[datetime] = None,
        relative_timestamp: Optional[str] = None,
        parent_message_id: Optional[str] = None,
        project_id: str = "Default",
    ) -> tuple[Message, Optional[CanonicalChange]]:
        now = datetime.now(timezone.utc)
        effective_created_at = created_at or now
        with self._cursor() as cur:
            self._ensure_project(cur, project_id)
            ref = self._get_external_ref(
                cur,
                project_id=project_id,
                platform_id=platform_id,
                external_type="message",
                external_namespace=external_namespace,
                external_id=external_id,
            )
            if ref is None:
                msg = Message(
                    type=message_type,
                    content=content,
                    conversation_id=conversation_id,
                    author_identity_id=author_identity_id,
                    parent_message_id=parent_message_id,
                    created_at=effective_created_at,
                    updated_at=now,
                    project_id=project_id,
                )
                cur.execute(
                    """
                    INSERT INTO canonical.messages (
                        id, project_id, conversation_id, author_identity_id, type, content,
                        parent_message_id, relative_timestamp, revision, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        msg.id,
                        project_id,
                        msg.conversation_id,
                        msg.author_identity_id,
                        msg.type,
                        msg.content,
                        msg.parent_message_id,
                        relative_timestamp,
                        msg.revision,
                        effective_created_at,
                        now,
                    ),
                )
                self._insert_external_ref(
                    cur,
                    project_id=project_id,
                    entity_type="Message",
                    entity_id=msg.id,
                    platform_id=platform_id,
                    external_type="message",
                    external_namespace=external_namespace,
                    external_id=external_id,
                    synced_at=now,
                )
                return msg, CanonicalChange(
                    entity_type="Message",
                    entity_id=msg.id,
                    operation=ChangeOperation.CREATE,
                    revision=msg.revision,
                    capture_id=capture_id,
                    project_id=project_id,
                )

            self._touch_external_ref(
                cur,
                project_id=project_id,
                platform_id=platform_id,
                external_type="message",
                external_namespace=external_namespace,
                external_id=external_id,
                synced_at=now,
            )
            cur.execute(
                """
                SELECT id, project_id, conversation_id, author_identity_id, type, content,
                       parent_message_id, relative_timestamp, revision, created_at, updated_at
                FROM canonical.messages
                WHERE id = %s
                """,
                (ref["entity_id"],),
            )
            row = cur.fetchone()
            assert row is not None
            msg = Message(
                id=row["id"],
                project_id=row["project_id"],
                conversation_id=row["conversation_id"],
                author_identity_id=row["author_identity_id"],
                type=row["type"],
                content=row["content"],
                parent_message_id=row["parent_message_id"],
                revision=row["revision"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            next_conv_id = conversation_id or msg.conversation_id
            next_author = author_identity_id if author_identity_id is not None else msg.author_identity_id
            next_rel_ts = (
                relative_timestamp
                if relative_timestamp is not None
                else row.get("relative_timestamp")
            )
            next_created_at = msg.created_at
            if created_at is not None and created_at != msg.created_at:
                if created_at < msg.created_at or (
                    msg.created_at.date() == msg.updated_at.date()
                    and created_at.date() != msg.created_at.date()
                ):
                    next_created_at = created_at
            if (
                msg.conversation_id == next_conv_id
                and msg.content == content
                and msg.type == message_type
                and msg.author_identity_id == next_author
                and next_rel_ts == row.get("relative_timestamp")
                and next_created_at == msg.created_at
            ):
                return msg, None

            msg.conversation_id = next_conv_id
            msg.content = content
            msg.type = message_type
            msg.author_identity_id = next_author
            msg.created_at = next_created_at
            msg.updated_at = now
            msg.revision += 1
            cur.execute(
                """
                UPDATE canonical.messages
                SET conversation_id = %s,
                    content = %s,
                    type = %s,
                    author_identity_id = %s,
                    created_at = %s,
                    relative_timestamp = %s,
                    revision = %s,
                    updated_at = %s
                WHERE id = %s
                """,
                (
                    msg.conversation_id,
                    msg.content,
                    msg.type,
                    msg.author_identity_id,
                    msg.created_at,
                    next_rel_ts,
                    msg.revision,
                    now,
                    msg.id,
                ),
            )
            return msg, CanonicalChange(
                entity_type="Message",
                entity_id=msg.id,
                operation=ChangeOperation.UPDATE,
                revision=msg.revision,
                capture_id=capture_id,
                project_id=project_id,
            )

    def upsert_mention(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        message_id: str,
        mentioned_identity_id: Optional[str],
        mention_text: str,
        is_explicit_link: bool,
        capture_id: str,
        created_at: Optional[datetime] = None,
        project_id: str = "Default",
    ) -> tuple[Mention, Optional[CanonicalChange]]:
        now = datetime.now(timezone.utc)
        effective_created_at = created_at or now
        with self._cursor() as cur:
            self._ensure_project(cur, project_id)
            ref = self._get_external_ref(
                cur,
                project_id=project_id,
                platform_id=platform_id,
                external_type="mention",
                external_namespace=external_namespace,
                external_id=external_id,
            )
            if ref is None:
                mention = Mention(
                    message_id=message_id,
                    mentioned_identity_id=mentioned_identity_id,
                    mention_text=mention_text,
                    is_explicit_link=is_explicit_link,
                    created_at=effective_created_at,
                    project_id=project_id,
                )
                cur.execute(
                    """
                    INSERT INTO canonical.mentions (
                        id, project_id, message_id, mentioned_identity_id, mention_text, is_explicit_link, created_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        mention.id,
                        project_id,
                        mention.message_id,
                        mention.mentioned_identity_id,
                        mention.mention_text,
                        mention.is_explicit_link,
                        effective_created_at,
                    ),
                )
                self._insert_external_ref(
                    cur,
                    project_id=project_id,
                    entity_type="Mention",
                    entity_id=mention.id,
                    platform_id=platform_id,
                    external_type="mention",
                    external_namespace=external_namespace,
                    external_id=external_id,
                    synced_at=now,
                )
                return mention, CanonicalChange(
                    entity_type="Mention",
                    entity_id=mention.id,
                    operation=ChangeOperation.CREATE,
                    revision=1,
                    capture_id=capture_id,
                    project_id=project_id,
                )

            self._touch_external_ref(
                cur,
                project_id=project_id,
                platform_id=platform_id,
                external_type="mention",
                external_namespace=external_namespace,
                external_id=external_id,
                synced_at=now,
            )
            cur.execute(
                """
                SELECT id, project_id, message_id, mentioned_identity_id, mention_text, is_explicit_link, created_at
                FROM canonical.mentions
                WHERE id = %s
                """,
                (ref["entity_id"],),
            )
            row = cur.fetchone()
            assert row is not None
            mention = Mention(
                id=row["id"],
                project_id=row["project_id"],
                message_id=row["message_id"],
                mentioned_identity_id=row["mentioned_identity_id"],
                mention_text=row["mention_text"],
                is_explicit_link=row["is_explicit_link"],
                created_at=row["created_at"],
            )
            next_mentioned_id = (
                mentioned_identity_id
                if mentioned_identity_id is not None
                else mention.mentioned_identity_id
            )
            if mention.mentioned_identity_id == next_mentioned_id and mention.mention_text == mention_text:
                return mention, None

            mention.mentioned_identity_id = next_mentioned_id
            mention.mention_text = mention_text
            cur.execute(
                """
                UPDATE canonical.mentions
                SET mentioned_identity_id = %s, mention_text = %s
                WHERE id = %s
                """,
                (mention.mentioned_identity_id, mention.mention_text, mention.id),
            )
            return mention, CanonicalChange(
                entity_type="Mention",
                entity_id=mention.id,
                operation=ChangeOperation.UPDATE,
                revision=2,
                capture_id=capture_id,
                project_id=project_id,
            )

    def upsert_notification(
        self,
        *,
        platform_id: str,
        external_namespace: str,
        external_id: str,
        recipient_identity_id: str,
        notification_type: str,
        related_object_type: Optional[str],
        related_object_id: Optional[str],
        capture_id: str,
        actor_identity_id: Optional[str] = None,
        summary: Optional[str] = None,
        source_url: Optional[str] = None,
        target_url: Optional[str] = None,
        relative_timestamp: Optional[str] = None,
        read_at: Optional[datetime] = None,
        created_at: Optional[datetime] = None,
        project_id: str = "Default",
    ) -> tuple[Notification, Optional[CanonicalChange]]:
        now = datetime.now(timezone.utc)
        effective_created_at = created_at or now
        with self._cursor() as cur:
            self._ensure_project(cur, project_id)
            self._ensure_platform(cur, platform_id)
            ref = self._get_external_ref(
                cur,
                project_id=project_id,
                platform_id=platform_id,
                external_type="notification",
                external_namespace=external_namespace,
                external_id=external_id,
            )
            if ref is None:
                notif = Notification(
                    recipient_identity_id=recipient_identity_id,
                    actor_identity_id=actor_identity_id,
                    type=notification_type,
                    related_object_type=related_object_type,
                    related_object_id=related_object_id,
                    summary=summary,
                    source_url=source_url,
                    target_url=target_url,
                    relative_timestamp=relative_timestamp,
                    created_at=effective_created_at,
                    updated_at=now,
                    read_at=read_at,
                    revision=1,
                    project_id=project_id,
                )
                cur.execute(
                    """
                    INSERT INTO canonical.notifications (
                        id, project_id, recipient_identity_id, actor_identity_id, type,
                        related_object_type, related_object_id, summary, source_url, target_url,
                        relative_timestamp, revision, created_at, updated_at, read_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        notif.id,
                        project_id,
                        notif.recipient_identity_id,
                        notif.actor_identity_id,
                        notif.type,
                        notif.related_object_type,
                        notif.related_object_id,
                        notif.summary,
                        notif.source_url,
                        notif.target_url,
                        notif.relative_timestamp,
                        notif.revision,
                        effective_created_at,
                        now,
                        notif.read_at,
                    ),
                )
                self._insert_external_ref(
                    cur,
                    project_id=project_id,
                    entity_type="Notification",
                    entity_id=notif.id,
                    platform_id=platform_id,
                    external_type="notification",
                    external_namespace=external_namespace,
                    external_id=external_id,
                    synced_at=now,
                )
                return notif, CanonicalChange(
                    entity_type="Notification",
                    entity_id=notif.id,
                    operation=ChangeOperation.CREATE,
                    revision=notif.revision,
                    capture_id=capture_id,
                    project_id=project_id,
                )

            self._touch_external_ref(
                cur,
                project_id=project_id,
                platform_id=platform_id,
                external_type="notification",
                external_namespace=external_namespace,
                external_id=external_id,
                synced_at=now,
            )
            cur.execute(
                """
                SELECT id, project_id, recipient_identity_id, actor_identity_id, type,
                       related_object_type, related_object_id, summary, source_url, target_url,
                       relative_timestamp, revision, created_at, updated_at, read_at
                FROM canonical.notifications
                WHERE id = %s
                """,
                (ref["entity_id"],),
            )
            row = cur.fetchone()
            assert row is not None
            notif = Notification(
                id=row["id"],
                project_id=row["project_id"],
                recipient_identity_id=row["recipient_identity_id"],
                actor_identity_id=row.get("actor_identity_id"),
                type=row["type"],
                related_object_type=row.get("related_object_type"),
                related_object_id=row.get("related_object_id"),
                summary=row.get("summary"),
                source_url=row.get("source_url"),
                target_url=row.get("target_url"),
                relative_timestamp=row.get("relative_timestamp"),
                revision=int(row.get("revision") or 1),
                created_at=row["created_at"],
                updated_at=row.get("updated_at") or row["created_at"],
                read_at=row.get("read_at"),
            )
            next_actor = actor_identity_id if actor_identity_id is not None else notif.actor_identity_id
            next_rel_type = related_object_type if related_object_type is not None else notif.related_object_type
            next_rel_id = related_object_id if related_object_id is not None else notif.related_object_id
            next_summary = summary if summary is not None else notif.summary
            next_source_url = source_url if source_url is not None else notif.source_url
            next_target_url = target_url if target_url is not None else notif.target_url
            next_rel_ts = relative_timestamp if relative_timestamp is not None else notif.relative_timestamp
            next_read_at = notif.read_at if notif.read_at is not None else read_at

            if (
                notif.type == notification_type
                and notif.actor_identity_id == next_actor
                and notif.related_object_type == next_rel_type
                and notif.related_object_id == next_rel_id
                and strip_volatile_notification_text(notif.summary)
                == strip_volatile_notification_text(next_summary)
                and notif.source_url == next_source_url
                and (
                    notif.target_url == next_target_url
                    or (
                        bool(extract_linkedin_activity_urn(notif.target_url))
                        and extract_linkedin_activity_urn(notif.target_url)
                        == extract_linkedin_activity_urn(next_target_url)
                    )
                )
                and notif.read_at == next_read_at
            ):
                return notif, None

            notif.type = notification_type
            notif.actor_identity_id = next_actor
            notif.related_object_type = next_rel_type
            notif.related_object_id = next_rel_id
            notif.summary = next_summary
            notif.source_url = next_source_url
            notif.target_url = next_target_url
            notif.relative_timestamp = next_rel_ts
            notif.read_at = next_read_at
            notif.updated_at = now
            notif.revision += 1
            cur.execute(
                """
                UPDATE canonical.notifications
                SET actor_identity_id = %s,
                    type = %s,
                    related_object_type = %s,
                    related_object_id = %s,
                    summary = %s,
                    source_url = %s,
                    target_url = %s,
                    relative_timestamp = %s,
                    read_at = %s,
                    revision = %s,
                    updated_at = %s
                WHERE id = %s
                """,
                (
                    notif.actor_identity_id,
                    notif.type,
                    notif.related_object_type,
                    notif.related_object_id,
                    notif.summary,
                    notif.source_url,
                    notif.target_url,
                    notif.relative_timestamp,
                    notif.read_at,
                    notif.revision,
                    now,
                    notif.id,
                ),
            )
            return notif, CanonicalChange(
                entity_type="Notification",
                entity_id=notif.id,
                operation=ChangeOperation.UPDATE,
                revision=notif.revision,
                capture_id=capture_id,
                project_id=project_id,
            )

    def record_changes(self, changes: list[CanonicalChange]) -> None:
        if not changes:
            return
        with self._cursor() as cur:
            for ch in changes:
                cur.execute(
                    """
                    INSERT INTO canonical.canonical_changes (
                        change_id, project_id, entity_type, entity_id, operation, revision, capture_id, occurred_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (change_id) DO NOTHING
                    """,
                    (
                        ch.change_id,
                        ch.project_id,
                        ch.entity_type,
                        ch.entity_id,
                        ch.operation.value,
                        ch.revision,
                        ch.capture_id,
                        ch.occurred_at,
                    ),
                )

    def should_skip_capture(
        self, relative_path: str, content_sha256: str, *, force: bool = False
    ) -> bool:
        if force:
            return False
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT content_sha256, status
                FROM ingestor.capture_files
                WHERE relative_path = %s
                """,
                (relative_path,),
            )
            row = cur.fetchone()
            if not row:
                return False
            return row["status"] == "ingested" and row["content_sha256"] == content_sha256

    def record_capture_file(
        self,
        *,
        relative_path: str,
        project_name: Optional[str],
        source_name: Optional[str],
        content_sha256: str,
        capture_id: str,
        status: str,
        entity_counts: dict[str, int] | None = None,
        warnings: list[str] | None = None,
        error_message: Optional[str] = None,
        normalizer_version: str = "1.0",
    ) -> None:
        now = datetime.now(timezone.utc)
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO ingestor.capture_files (
                    id, relative_path, project_name, source_name, content_sha256,
                    capture_id, status, entity_counts, warnings, error_message,
                    normalizer_version, ingested_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (relative_path) DO UPDATE
                SET project_name = EXCLUDED.project_name,
                    source_name = EXCLUDED.source_name,
                    content_sha256 = EXCLUDED.content_sha256,
                    capture_id = EXCLUDED.capture_id,
                    status = EXCLUDED.status,
                    entity_counts = EXCLUDED.entity_counts,
                    warnings = EXCLUDED.warnings,
                    error_message = EXCLUDED.error_message,
                    normalizer_version = EXCLUDED.normalizer_version,
                    updated_at = EXCLUDED.updated_at
                """,
                (
                    str(uuid.uuid4()),
                    relative_path,
                    project_name,
                    source_name,
                    content_sha256,
                    capture_id,
                    status,
                    self._wrap_json(entity_counts or {}),
                    self._wrap_json(warnings or []),
                    error_message,
                    normalizer_version,
                    now,
                    now,
                ),
            )

    def get_stats(self) -> dict[str, Any]:
        with self._cursor() as cur:
            counts: dict[str, int] = {}
            table_map = {
                "projects": "canonical.projects",
                "conversations": "canonical.conversations",
                "messages": "canonical.messages",
                "identities": "canonical.platform_identities",
                "mentions": "canonical.mentions",
                "notifications": "canonical.notifications",
                "externalReferences": "canonical.external_references",
                "canonicalChanges": "canonical.canonical_changes",
                "quarantinedCaptures": "ingestor.quarantined_captures",
            }
            for key, fq_table in table_map.items():
                cur.execute(f"SELECT COUNT(*) AS cnt FROM {fq_table}")
                row = cur.fetchone()
                counts[key] = int(row["cnt"]) if row else 0

            cur.execute(
                """
                SELECT status, COUNT(*) AS cnt
                FROM ingestor.capture_files
                GROUP BY status
                """
            )
            by_status = {str(r["status"]): int(r["cnt"]) for r in cur.fetchall()}

            cur.execute(
                """
                SELECT project_id, COUNT(*) AS cnt
                FROM canonical.conversations
                GROUP BY project_id
                """
            )
            convs_by_project = {str(r["project_id"]): int(r["cnt"]) for r in cur.fetchall()}

            cur.execute(
                """
                SELECT relative_path, project_name, status, content_sha256, entity_counts, updated_at
                FROM ingestor.capture_files
                ORDER BY updated_at DESC
                LIMIT 10
                """
            )
            recent = [
                {
                    "relativePath": r["relative_path"],
                    "project": r["project_name"],
                    "status": r["status"],
                    "sha256": r["content_sha256"],
                    "entityCounts": r["entity_counts"],
                    "updatedAt": (
                        r["updated_at"].isoformat()
                        if hasattr(r["updated_at"], "isoformat")
                        else str(r["updated_at"])
                    ),
                }
                for r in cur.fetchall()
            ]
            return {
                "counts": counts,
                "captureFilesByStatus": by_status,
                "conversationsByProject": convs_by_project,
                "recentCaptureFiles": recent,
            }
