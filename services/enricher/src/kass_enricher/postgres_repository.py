from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Optional
from urllib.parse import unquote
import uuid

from kass_canonical import Intent, Person
from kass_contracts import (
    AssignmentSource,
    EnrichmentChange,
    best_person_display_name,
    is_url_like,
    normalize_linkedin_profile_url,
    sanitize_display_name,
)
from kass_enricher.models import (
    CONVERSATION_ENRICHMENT_PIPELINE,
    PERSON_RESOLUTION_PIPELINE,
    ConversationContext,
    ConversationMessageRecord,
    ConversationParticipantRecord,
    EventCorrelationMatch,
    SpamAssessmentResult,
    UnresolvedIdentity,
    is_other_review_intent,
)
from kass_enricher.repository import _normalize_key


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


class PostgresEnrichmentRepository:
    """PostgreSQL-backed EnrichmentRepository with auto-detection of un-enriched canonical rows."""

    def __init__(
        self,
        dsn: str,
        *,
        connect_fn: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self._dsn = dsn.replace("postgresql+psycopg://", "postgresql://", 1)
        if connect_fn is not None:
            self._connect_fn = connect_fn
        else:
            import psycopg
            from psycopg.rows import dict_row

            self._connect_fn = lambda d: psycopg.connect(d, row_factory=dict_row)

    @contextmanager
    def _cursor(self) -> Iterator[Any]:
        conn = self._connect_fn(self._dsn)
        try:
            with conn.cursor() as cur:
                yield cur
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def ping(self) -> bool:
        with self._cursor() as cur:
            cur.execute("SELECT 1 AS ok")
            row = cur.fetchone()
            return bool(row and row.get("ok") == 1)

    def ensure_schema(self) -> None:
        sql_files = _find_schema_sql_files()
        if not sql_files:
            raise RuntimeError("No SQL schema files found under infra/db/")
        statements = [p.read_text(encoding="utf-8") for p in sql_files]
        with self._cursor() as cur:
            for sql_text in statements:
                cur.execute(sql_text)
        self.repair_corrupted_person_names()

    def repair_corrupted_person_names(self) -> dict[str, int]:
        """Clean raw URL display_names/profile_urls and repair URL-named canonical.people rows."""
        identities_cleaned = 0
        people_renamed = 0
        people_merged = 0

        with self._cursor() as cur:
            # 1. Clean raw URLs out of canonical.platform_identities.display_name and strip tracking params
            cur.execute(
                r"""
                SELECT id, display_name, vanity_name, profile_url
                FROM canonical.platform_identities
                WHERE display_name ~* '^\s*(https?://|www\.)'
                   OR (profile_url IS NOT NULL AND profile_url ~ '[?#]')
                   OR (vanity_name IS NOT NULL AND vanity_name ~ '%[0-9A-Fa-f]{2}')
                """
            )
            for row in cur.fetchall():
                clean_display = sanitize_display_name(row["display_name"])
                clean_profile = (
                    normalize_linkedin_profile_url(row["profile_url"]) or row["profile_url"]
                )
                clean_vanity = (
                    unquote(row["vanity_name"]).strip()
                    if row["vanity_name"]
                    else row["vanity_name"]
                )
                if (
                    clean_display != row["display_name"]
                    or clean_profile != row["profile_url"]
                    or clean_vanity != row["vanity_name"]
                ):
                    cur.execute(
                        """
                        UPDATE canonical.platform_identities
                        SET display_name = %s,
                            profile_url = %s,
                            vanity_name = %s
                        WHERE id = %s
                        """,
                        (clean_display, clean_profile, clean_vanity, row["id"]),
                    )
                    identities_cleaned += 1

            # 2. Repair canonical.people rows whose name was populated with a URL (or empty)
            cur.execute(
                """
                SELECT id, project_id, name
                FROM canonical.people
                WHERE name ~* '^\\s*(https?://|www\\.)'
                   OR TRIM(name) = ''
                """
            )
            bad_people = cur.fetchall()
            for prow in bad_people:
                cur.execute(
                    """
                    SELECT id, platform_id, username, vanity_name, display_name, profile_url
                    FROM canonical.platform_identities
                    WHERE person_id = %s
                    ORDER BY id ASC
                    """,
                    (prow["id"],),
                )
                linked_idents = cur.fetchall()

                # Check if another clean Person already owns the same normalized handle in this project
                canonical_target_person_id: Optional[str] = None
                for li in linked_idents:
                    norm_prof = _normalize_key(li["profile_url"])
                    norm_van = _normalize_key(li["vanity_name"])
                    if norm_prof or norm_van:
                        clauses: list[str] = []
                        params: list[Any] = [prow["project_id"], prow["id"]]
                        if norm_prof:
                            clauses.append(
                                "LOWER(RTRIM(SPLIT_PART(SPLIT_PART(TRIM(other.profile_url), '?', 1), '#', 1), '/')) = %s"
                            )
                            params.append(norm_prof)
                        if norm_van:
                            clauses.append("LOWER(TRIM(other.vanity_name)) = %s")
                            params.append(norm_van)
                        cur.execute(
                            f"""
                            SELECT p.id
                            FROM canonical.platform_identities other
                            JOIN canonical.people p ON p.id = other.person_id
                            WHERE other.project_id = %s
                              AND other.person_id <> %s
                              AND NOT (p.name ~* '^\\s*(https?://|www\\.)')
                              AND TRIM(p.name) <> ''
                              AND ({" OR ".join(clauses)})
                            LIMIT 1
                            """,
                            params,
                        )
                        found = cur.fetchone()
                        if found is not None:
                            canonical_target_person_id = found["id"]
                            break

                if canonical_target_person_id:
                    cur.execute(
                        """
                        UPDATE canonical.platform_identities
                        SET person_id = %s
                        WHERE person_id = %s
                        """,
                        (canonical_target_person_id, prow["id"]),
                    )
                    cur.execute(
                        "DELETE FROM canonical.people WHERE id = %s",
                        (prow["id"],),
                    )
                    people_merged += 1
                    continue

                chosen_name: Optional[str] = None
                for li in linked_idents:
                    clean_d = sanitize_display_name(li["display_name"])
                    if clean_d:
                        chosen_name = clean_d
                        break
                if not chosen_name:
                    first = linked_idents[0] if linked_idents else {}
                    chosen_name = best_person_display_name(
                        display_name=first.get("display_name"),
                        vanity_name=first.get("vanity_name"),
                        username=first.get("username"),
                        profile_url=first.get("profile_url") or prow["name"],
                        fallback_id=prow["id"],
                    )

                if chosen_name and not is_url_like(chosen_name):
                    cur.execute(
                        "UPDATE canonical.people SET name = %s WHERE id = %s",
                        (chosen_name, prow["id"]),
                    )
                    people_renamed += 1

        return {
            "identities_cleaned": identities_cleaned,
            "people_renamed": people_renamed,
            "people_merged": people_merged,
        }

    def list_enabled_intents(self) -> list[Intent]:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT id, name, description, enabled
                FROM enrichment.intents
                WHERE enabled = TRUE
                ORDER BY id ASC
                """
            )
            rows = cur.fetchall()
            return [
                Intent(
                    id=row["id"],
                    name=row["name"],
                    description=row["description"] or "",
                    enabled=bool(row["enabled"]),
                )
                for row in rows
            ]

    def _next_change_revision(self, cur: Any, entity_type: str, entity_id: str) -> int:
        cur.execute(
            """
            SELECT COALESCE(MAX(revision), 0) AS max_rev
            FROM enrichment.enrichment_changes
            WHERE entity_type = %s AND entity_id = %s
            """,
            (entity_type, entity_id),
        )
        row = cur.fetchone()
        return int(row["max_rev"]) + 1 if row else 1

    def _record_change(self, cur: Any, change: EnrichmentChange) -> None:
        cur.execute(
            """
            INSERT INTO enrichment.enrichment_changes (
                change_id, project_id, entity_type, entity_id, enrichment_type,
                revision, input_revision, assignment_source, confidence,
                model_or_rule_version, evidence, occurred_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                change.change_id,
                change.project_id,
                change.entity_type,
                change.entity_id,
                change.enrichment_type,
                change.revision,
                change.input_revision,
                change.assignment_source.value,
                change.confidence,
                change.model_or_rule_version,
                change.evidence,
                change.occurred_at,
            ),
        )

    def find_identities_needing_resolution(
        self,
        *,
        project_id: Optional[str] = None,
        force: bool = False,
        limit: int = 200,
    ) -> list[UnresolvedIdentity]:
        filters = ["pi.identity_type = 'person'"]
        params: list[Any] = [PERSON_RESOLUTION_PIPELINE]

        if project_id:
            filters.append("pi.project_id = %s")
            params.append(project_id)

        if not force:
            filters.append("pi.person_id IS NULL")
            filters.append(
                "(es.entity_id IS NULL OR (es.status = 'failed' AND es.updated_at < NOW() - INTERVAL '30 seconds'))"
            )

        where_sql = " AND ".join(filters)
        params.append(limit)

        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    pi.id AS identity_id,
                    pi.project_id,
                    pi.platform_id,
                    pi.person_id,
                    pi.identity_type,
                    pi.username,
                    pi.vanity_name,
                    pi.display_name,
                    pi.profile_url
                FROM canonical.platform_identities pi
                LEFT JOIN enrichment.entity_state es
                  ON es.entity_type = 'PlatformIdentity'
                 AND es.entity_id = pi.id
                 AND es.pipeline_name = %s
                WHERE {where_sql}
                ORDER BY CASE WHEN es.entity_id IS NULL THEN 0 ELSE 1 END, pi.id ASC
                LIMIT %s
                """,
                params,
            )
            rows = cur.fetchall()
            if not rows:
                return []

            identity_ids = [row["identity_id"] for row in rows]
            cur.execute(
                """
                SELECT entity_id, external_id
                FROM canonical.external_references
                WHERE entity_type = 'PlatformIdentity'
                  AND entity_id = ANY(%s)
                  AND deleted_at IS NULL
                """,
                (identity_ids,),
            )
            ext_map: dict[str, list[str]] = {}
            for ref in cur.fetchall():
                ext_map.setdefault(ref["entity_id"], []).append(ref["external_id"])

            return [
                UnresolvedIdentity(
                    identity_id=row["identity_id"],
                    project_id=row["project_id"],
                    platform_id=row["platform_id"],
                    person_id=row["person_id"],
                    identity_type=row["identity_type"] or "person",
                    username=row["username"],
                    vanity_name=row["vanity_name"],
                    display_name=row["display_name"],
                    profile_url=row["profile_url"],
                    external_ids=tuple(ext_map.get(row["identity_id"], [])),
                )
                for row in rows
            ]

    def resolve_identity_to_person(
        self,
        identity: UnresolvedIdentity,
        *,
        source: AssignmentSource,
        model_or_rule_version: str,
    ) -> tuple[Person, Optional[EnrichmentChange]]:
        if identity.identity_type != "person":
            raise ValueError("Cannot create Person for non-person identity")

        now = datetime.now(timezone.utc)
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT id, project_id, person_id, username, vanity_name, display_name, profile_url
                FROM canonical.platform_identities
                WHERE id = %s
                """,
                (identity.identity_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise ValueError(f"PlatformIdentity '{identity.identity_id}' not found")

            person_id = row["person_id"]
            if person_id:
                cur.execute(
                    "SELECT id, project_id, name FROM canonical.people WHERE id = %s",
                    (person_id,),
                )
                prow = cur.fetchone()
                if prow:
                    self._upsert_entity_state(
                        cur,
                        entity_type="PlatformIdentity",
                        entity_id=identity.identity_id,
                        pipeline_name=PERSON_RESOLUTION_PIPELINE,
                        project_id=row["project_id"],
                        revision=1,
                        source_updated_at=now,
                        model_or_rule_version=model_or_rule_version,
                        status="succeeded",
                    )
                    return Person(
                        id=prow["id"],
                        project_id=prow["project_id"],
                        name=prow["name"],
                    ), None

            # Look for an existing Person within the same project by strong native handles only
            matched_person: Optional[dict[str, Any]] = None
            norm_profile = _normalize_key(row["profile_url"])
            norm_vanity = _normalize_key(row["vanity_name"])

            if norm_profile or norm_vanity:
                match_clauses: list[str] = []
                match_params: list[Any] = [row["project_id"], identity.platform_id]
                if norm_profile:
                    match_clauses.append(
                        "LOWER(RTRIM(SPLIT_PART(SPLIT_PART(TRIM(other.profile_url), '?', 1), '#', 1), '/')) = %s"
                    )
                    match_params.append(norm_profile)
                if norm_vanity:
                    match_clauses.append("LOWER(TRIM(other.vanity_name)) = %s")
                    match_params.append(norm_vanity)
                cur.execute(
                    f"""
                    SELECT p.id, p.project_id, p.name
                    FROM canonical.platform_identities other
                    JOIN canonical.people p ON p.id = other.person_id
                    WHERE other.project_id = %s
                      AND other.platform_id = %s
                      AND other.person_id IS NOT NULL
                      AND ({" OR ".join(match_clauses)})
                    LIMIT 1
                    """,
                    match_params,
                )
                matched_person = cur.fetchone()

            if matched_person is None and identity.external_ids:
                cur.execute(
                    """
                    SELECT p.id, p.project_id, p.name
                    FROM canonical.external_references er
                    JOIN canonical.platform_identities other ON other.id = er.entity_id
                    JOIN canonical.people p ON p.id = other.person_id
                    WHERE er.project_id = %s
                      AND er.platform_id = %s
                      AND er.entity_type = 'PlatformIdentity'
                      AND er.external_id = ANY(%s)
                      AND other.person_id IS NOT NULL
                    LIMIT 1
                    """,
                    (
                        row["project_id"],
                        identity.platform_id,
                        list(identity.external_ids),
                    ),
                )
                matched_person = cur.fetchone()

            if matched_person is not None:
                person = Person(
                    id=matched_person["id"],
                    project_id=matched_person["project_id"],
                    name=matched_person["name"],
                )
            else:
                display_name = best_person_display_name(
                    display_name=row["display_name"],
                    vanity_name=row["vanity_name"],
                    username=row["username"],
                    profile_url=row["profile_url"],
                    fallback_id=row["id"],
                )
                person = Person(name=display_name, project_id=row["project_id"])
                cur.execute(
                    """
                    INSERT INTO canonical.people (id, project_id, name)
                    VALUES (%s, %s, %s)
                    """,
                    (person.id, person.project_id, person.name),
                )

            cur.execute(
                """
                UPDATE canonical.platform_identities
                SET person_id = %s
                WHERE id = %s
                """,
                (person.id, identity.identity_id),
            )

            self._upsert_entity_state(
                cur,
                entity_type="PlatformIdentity",
                entity_id=identity.identity_id,
                pipeline_name=PERSON_RESOLUTION_PIPELINE,
                project_id=row["project_id"],
                revision=1,
                source_updated_at=now,
                model_or_rule_version=model_or_rule_version,
                status="succeeded",
            )
            change = EnrichmentChange(
                entity_type="PlatformIdentity",
                entity_id=identity.identity_id,
                enrichment_type="person_resolution",
                revision=self._next_change_revision(
                    cur, "PlatformIdentity", identity.identity_id
                ),
                input_revision=1,
                assignment_source=source,
                project_id=row["project_id"],
                confidence=1.0,
                model_or_rule_version=model_or_rule_version,
                evidence=f"person_id={person.id}",
                occurred_at=now,
            )
            self._record_change(cur, change)
            return person, change

    def mark_identity_failed(
        self,
        identity: UnresolvedIdentity,
        *,
        error_message: str,
        model_or_rule_version: str,
    ) -> None:
        with self._cursor() as cur:
            self._upsert_entity_state(
                cur,
                entity_type="PlatformIdentity",
                entity_id=identity.identity_id,
                pipeline_name=PERSON_RESOLUTION_PIPELINE,
                project_id=identity.project_id,
                revision=0,
                source_updated_at=None,
                model_or_rule_version=model_or_rule_version,
                status="failed",
                error_message=error_message,
            )

    def find_conversations_needing_enrichment(
        self,
        *,
        project_id: Optional[str] = None,
        force: bool = False,
        limit: int = 50,
    ) -> list[ConversationContext]:
        filters = ["1=1"]
        params: list[Any] = [CONVERSATION_ENRICHMENT_PIPELINE]

        if project_id:
            filters.append("c.project_id = %s")
            params.append(project_id)

        if not force:
            filters.append(
                """(
                    es.entity_id IS NULL
                    OR c.revision > es.last_enriched_input_revision
                    OR (
                        es.last_source_updated_at IS NOT NULL
                        AND GREATEST(c.updated_at, COALESCE(msg_agg.max_msg_updated_at, c.updated_at)) > es.last_source_updated_at
                    )
                    OR (es.status = 'failed' AND es.updated_at < NOW() - INTERVAL '30 seconds')
                )"""
            )

        where_sql = " AND ".join(filters)
        limit_sql = ""
        if limit > 0:
            limit_sql = "LIMIT %s"
            params.append(limit)

        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT c.id
                FROM canonical.conversations c
                LEFT JOIN enrichment.entity_state es
                  ON es.entity_type = 'Conversation'
                 AND es.entity_id = c.id
                 AND es.pipeline_name = %s
                LEFT JOIN (
                    SELECT conversation_id, MAX(updated_at) AS max_msg_updated_at
                    FROM canonical.messages
                    GROUP BY conversation_id
                ) msg_agg ON msg_agg.conversation_id = c.id
                WHERE {where_sql}
                ORDER BY CASE WHEN es.entity_id IS NULL THEN 0 ELSE 1 END,
                         COALESCE(msg_agg.max_msg_updated_at, c.updated_at) DESC,
                         c.id ASC
                {limit_sql}
                """,
                params,
            )
            conv_ids = [row["id"] for row in cur.fetchall()]
            return [
                ctx
                for cid in conv_ids
                if (ctx := self._load_conversation_context(cur, cid)) is not None
            ]

    def get_conversation_context(
        self, conversation_id: str
    ) -> Optional[ConversationContext]:
        with self._cursor() as cur:
            return self._load_conversation_context(cur, conversation_id)

    def _load_conversation_context(
        self, cur: Any, conversation_id: str
    ) -> Optional[ConversationContext]:
        cur.execute(
            """
            SELECT id, project_id, platform_id, subject, revision, updated_at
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
                pi.id AS identity_id,
                pi.person_id,
                pi.display_name,
                pi.vanity_name,
                pi.profile_url,
                pi.identity_type
            FROM canonical.conversation_participants cp
            JOIN canonical.platform_identities pi ON pi.id = cp.platform_identity_id
            WHERE cp.conversation_id = %s
            ORDER BY pi.display_name ASC NULLS LAST, pi.id ASC
            """,
            (conversation_id,),
        )
        participants = [
            ConversationParticipantRecord(
                identity_id=row["identity_id"],
                person_id=row["person_id"],
                display_name=row["display_name"],
                vanity_name=row["vanity_name"],
                profile_url=row["profile_url"],
                identity_type=row["identity_type"] or "person",
            )
            for row in cur.fetchall()
        ]

        cur.execute(
            """
            SELECT
                m.id,
                m.content,
                m.author_identity_id,
                pi.display_name AS author_display_name,
                pi.vanity_name AS author_vanity_name,
                pi.profile_url AS author_profile_url,
                pi.identity_type AS author_identity_type,
                m.relative_timestamp,
                m.created_at,
                m.updated_at
            FROM canonical.messages m
            LEFT JOIN canonical.platform_identities pi ON pi.id = m.author_identity_id
            WHERE m.conversation_id = %s
            ORDER BY m.created_at ASC, m.id ASC
            """,
            (conversation_id,),
        )
        messages = [
            ConversationMessageRecord(
                id=row["id"],
                content=row["content"] or "",
                author_identity_id=row["author_identity_id"],
                author_display_name=row["author_display_name"],
                author_vanity_name=row["author_vanity_name"],
                author_profile_url=row["author_profile_url"],
                author_identity_type=row["author_identity_type"] or "person",
                relative_timestamp=row["relative_timestamp"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            for row in cur.fetchall()
        ]

        return ConversationContext(
            conversation_id=conv["id"],
            project_id=conv["project_id"],
            platform_id=conv["platform_id"],
            subject=conv["subject"],
            revision=int(conv["revision"]),
            updated_at=conv["updated_at"],
            participants=participants,
            messages=messages,
        )

    def assign_intent(
        self,
        *,
        conversation_id: str,
        intent_id: str,
        source: AssignmentSource,
        input_revision: int,
        project_id: str = "Default",
        confidence: float | None = None,
        evidence: str | None = None,
        llm_description: str | None = None,
        model_or_rule_version: str | None = None,
    ) -> EnrichmentChange | None:
        now = datetime.now(timezone.utc)
        stored_llm_desc = (
            (llm_description.strip() or None)
            if (llm_description and is_other_review_intent(intent_id))
            else None
        )
        with self._cursor() as cur:
            cur.execute(
                "SELECT id, enabled FROM enrichment.intents WHERE id = %s",
                (intent_id,),
            )
            intent_row = cur.fetchone()
            if intent_row is None or not intent_row["enabled"]:
                raise ValueError(f"Intent '{intent_id}' is missing or disabled")

            cur.execute(
                """
                SELECT assignment_source, confidence, evidence, llm_description
                FROM enrichment.conversation_intents
                WHERE conversation_id = %s AND intent_id = %s
                """,
                (conversation_id, intent_id),
            )
            existing = cur.fetchone()
            if existing is not None:
                if (
                    existing["assignment_source"] == AssignmentSource.HUMAN.value
                    and source != AssignmentSource.HUMAN
                ):
                    return None
                if (
                    existing["assignment_source"] == source.value
                    and existing["confidence"] == confidence
                    and existing["evidence"] == evidence
                    and existing.get("llm_description") == stored_llm_desc
                ):
                    return None
                cur.execute(
                    """
                    UPDATE enrichment.conversation_intents
                    SET assignment_source = %s,
                        confidence = %s,
                        evidence = %s,
                        llm_description = %s,
                        input_revision = %s,
                        model_or_rule_version = %s,
                        updated_at = %s
                    WHERE conversation_id = %s AND intent_id = %s
                    """,
                    (
                        source.value,
                        confidence,
                        evidence,
                        stored_llm_desc,
                        input_revision,
                        model_or_rule_version,
                        now,
                        conversation_id,
                        intent_id,
                    ),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO enrichment.conversation_intents (
                        conversation_id, intent_id, project_id, assignment_source,
                        assigned_at, confidence, evidence, llm_description,
                        input_revision, model_or_rule_version, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        conversation_id,
                        intent_id,
                        project_id,
                        source.value,
                        now,
                        confidence,
                        evidence,
                        stored_llm_desc,
                        input_revision,
                        model_or_rule_version,
                        now,
                    ),
                )

            detail = stored_llm_desc or evidence
            change = EnrichmentChange(
                entity_type="Conversation",
                entity_id=conversation_id,
                enrichment_type="intent",
                revision=self._next_change_revision(
                    cur, "Conversation", conversation_id
                ),
                input_revision=input_revision,
                assignment_source=source,
                project_id=project_id,
                confidence=confidence,
                model_or_rule_version=model_or_rule_version,
                evidence=f"{intent_id}: {detail}" if detail else intent_id,
                occurred_at=now,
            )
            self._record_change(cur, change)
            return change

    def sync_non_human_intents(
        self,
        *,
        conversation_id: str,
        keep_intent_ids: list[str],
        project_id: str,
        input_revision: int,
        source: AssignmentSource,
        model_or_rule_version: str,
    ) -> list[EnrichmentChange]:
        now = datetime.now(timezone.utc)
        with self._cursor() as cur:
            if keep_intent_ids:
                cur.execute(
                    """
                    DELETE FROM enrichment.conversation_intents
                    WHERE conversation_id = %s
                      AND assignment_source <> %s
                      AND NOT (intent_id = ANY(%s))
                    RETURNING intent_id
                    """,
                    (conversation_id, AssignmentSource.HUMAN.value, keep_intent_ids),
                )
            else:
                cur.execute(
                    """
                    DELETE FROM enrichment.conversation_intents
                    WHERE conversation_id = %s
                      AND assignment_source <> %s
                    RETURNING intent_id
                    """,
                    (conversation_id, AssignmentSource.HUMAN.value),
                )
            removed_rows = cur.fetchall()
            changes: list[EnrichmentChange] = []
            for row in removed_rows:
                change = EnrichmentChange(
                    entity_type="Conversation",
                    entity_id=conversation_id,
                    enrichment_type="intent",
                    revision=self._next_change_revision(
                        cur, "Conversation", conversation_id
                    ),
                    input_revision=input_revision,
                    assignment_source=source,
                    project_id=project_id,
                    model_or_rule_version=model_or_rule_version,
                    evidence=f"removed stale intent: {row['intent_id']}",
                    occurred_at=now,
                )
                self._record_change(cur, change)
                changes.append(change)
            return changes

    def record_spam_assessment(
        self,
        *,
        conversation_id: str,
        project_id: str,
        input_revision: int,
        assessment: SpamAssessmentResult,
        source: AssignmentSource,
        model_or_rule_version: str,
    ) -> EnrichmentChange | None:
        now = datetime.now(timezone.utc)
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT is_spam, spam_confidence, spam_reason, spam_assignment_source
                FROM enrichment.conversation_assessments
                WHERE conversation_id = %s
                """,
                (conversation_id,),
            )
            existing = cur.fetchone()
            if existing is not None:
                if (
                    existing["spam_assignment_source"] == AssignmentSource.HUMAN.value
                    and source != AssignmentSource.HUMAN
                ):
                    return None
                if (
                    bool(existing["is_spam"]) == assessment.is_spam
                    and existing["spam_assignment_source"] == source.value
                    and existing["spam_confidence"] == assessment.confidence
                    and existing.get("spam_reason") == assessment.reason
                ):
                    return None

            cur.execute(
                """
                INSERT INTO enrichment.conversation_assessments (
                    conversation_id, project_id, is_spam, spam_confidence, spam_reason,
                    spam_assignment_source, input_revision, model_or_rule_version,
                    assessed_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (conversation_id) DO UPDATE SET
                    is_spam = EXCLUDED.is_spam,
                    spam_confidence = EXCLUDED.spam_confidence,
                    spam_reason = EXCLUDED.spam_reason,
                    spam_assignment_source = EXCLUDED.spam_assignment_source,
                    input_revision = EXCLUDED.input_revision,
                    model_or_rule_version = EXCLUDED.model_or_rule_version,
                    updated_at = EXCLUDED.updated_at
                """,
                (
                    conversation_id,
                    project_id,
                    assessment.is_spam,
                    assessment.confidence,
                    assessment.reason,
                    source.value,
                    input_revision,
                    model_or_rule_version,
                    now,
                    now,
                ),
            )
            change = EnrichmentChange(
                entity_type="Conversation",
                entity_id=conversation_id,
                enrichment_type="spam_assessment",
                revision=self._next_change_revision(
                    cur, "Conversation", conversation_id
                ),
                input_revision=input_revision,
                assignment_source=source,
                project_id=project_id,
                confidence=assessment.confidence,
                model_or_rule_version=model_or_rule_version,
                evidence=assessment.reason,
                occurred_at=now,
            )
            self._record_change(cur, change)
            return change

    def record_event_correlation(
        self,
        *,
        conversation_id: str,
        project_id: str,
        input_revision: int,
        match: EventCorrelationMatch,
        source: AssignmentSource,
        model_or_rule_version: str,
    ) -> EnrichmentChange | None:
        now = datetime.now(timezone.utc)
        event_name = match.name.strip()
        if not event_name:
            return None

        with self._cursor() as cur:
            cur.execute(
                """
                SELECT id
                FROM enrichment.events
                WHERE project_id = %s AND LOWER(TRIM(name)) = LOWER(TRIM(%s))
                LIMIT 1
                """,
                (project_id, event_name),
            )
            ev_row = cur.fetchone()
            if ev_row is not None:
                event_id = ev_row["id"]
                if match.organization or match.location:
                    cur.execute(
                        """
                        UPDATE enrichment.events
                        SET organization = COALESCE(organization, %s),
                            location = COALESCE(location, %s),
                            updated_at = %s
                        WHERE id = %s
                        """,
                        (match.organization, match.location, now, event_id),
                    )
            else:
                event_id = str(uuid.uuid4())
                cur.execute(
                    """
                    INSERT INTO enrichment.events (
                        id, project_id, name, organization, location, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        event_id,
                        project_id,
                        event_name,
                        match.organization,
                        match.location,
                        now,
                        now,
                    ),
                )

            cur.execute(
                """
                SELECT assignment_source, confidence, evidence
                FROM enrichment.conversation_events
                WHERE conversation_id = %s AND event_id = %s
                """,
                (conversation_id, event_id),
            )
            existing = cur.fetchone()
            if existing is not None:
                if (
                    existing["assignment_source"] == AssignmentSource.HUMAN.value
                    and source != AssignmentSource.HUMAN
                ):
                    return None
                if (
                    existing["assignment_source"] == source.value
                    and existing["confidence"] == match.confidence
                    and existing.get("evidence") == match.evidence
                ):
                    return None
                cur.execute(
                    """
                    UPDATE enrichment.conversation_events
                    SET assignment_source = %s,
                        confidence = %s,
                        evidence = %s,
                        input_revision = %s,
                        model_or_rule_version = %s,
                        assigned_at = %s
                    WHERE conversation_id = %s AND event_id = %s
                    """,
                    (
                        source.value,
                        match.confidence,
                        match.evidence,
                        input_revision,
                        model_or_rule_version,
                        now,
                        conversation_id,
                        event_id,
                    ),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO enrichment.conversation_events (
                        conversation_id, event_id, project_id, assignment_source,
                        confidence, evidence, input_revision, model_or_rule_version, assigned_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        conversation_id,
                        event_id,
                        project_id,
                        source.value,
                        match.confidence,
                        match.evidence,
                        input_revision,
                        model_or_rule_version,
                        now,
                    ),
                )

            change = EnrichmentChange(
                entity_type="Conversation",
                entity_id=conversation_id,
                enrichment_type="event_correlation",
                revision=self._next_change_revision(
                    cur, "Conversation", conversation_id
                ),
                input_revision=input_revision,
                assignment_source=source,
                project_id=project_id,
                confidence=match.confidence,
                model_or_rule_version=model_or_rule_version,
                evidence=match.evidence or event_name,
                occurred_at=now,
            )
            self._record_change(cur, change)
            return change

    def record_reply_suggestion(
        self,
        *,
        conversation_id: str,
        project_id: str,
        input_revision: int,
        draft_text: str,
        rationale: Optional[str],
        source: AssignmentSource,
        model_or_rule_version: str,
    ) -> EnrichmentChange | None:
        now = datetime.now(timezone.utc)
        cleaned = draft_text.strip()
        if not cleaned:
            return None

        with self._cursor() as cur:
            cur.execute(
                """
                SELECT id, draft_text, status
                FROM enrichment.reply_suggestions
                WHERE conversation_id = %s
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (conversation_id,),
            )
            latest = cur.fetchone()
            if latest is not None:
                if latest["status"] == "approved":
                    return None
                if latest["draft_text"] == cleaned:
                    return None

            suggestion_id = str(uuid.uuid4())
            cur.execute(
                """
                INSERT INTO enrichment.reply_suggestions (
                    id, project_id, conversation_id, input_revision, draft_text,
                    rationale, assignment_source, model_or_rule_version, status,
                    created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'draft', %s, %s)
                """,
                (
                    suggestion_id,
                    project_id,
                    conversation_id,
                    input_revision,
                    cleaned,
                    rationale,
                    source.value,
                    model_or_rule_version,
                    now,
                    now,
                ),
            )
            change = EnrichmentChange(
                entity_type="Conversation",
                entity_id=conversation_id,
                enrichment_type="reply_suggestion",
                revision=self._next_change_revision(
                    cur, "Conversation", conversation_id
                ),
                input_revision=input_revision,
                assignment_source=source,
                project_id=project_id,
                model_or_rule_version=model_or_rule_version,
                evidence=rationale,
                occurred_at=now,
            )
            self._record_change(cur, change)
            return change

    def _upsert_entity_state(
        self,
        cur: Any,
        *,
        entity_type: str,
        entity_id: str,
        pipeline_name: str,
        project_id: str,
        revision: int,
        source_updated_at: Optional[datetime],
        model_or_rule_version: str,
        status: str,
        error_message: Optional[str] = None,
    ) -> None:
        now = datetime.now(timezone.utc)
        cur.execute(
            """
            INSERT INTO enrichment.entity_state (
                entity_type, entity_id, pipeline_name, project_id,
                last_enriched_input_revision, last_source_updated_at,
                model_or_rule_version, status, error_message, enriched_at, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (entity_type, entity_id, pipeline_name) DO UPDATE SET
                project_id = EXCLUDED.project_id,
                last_enriched_input_revision = CASE
                    WHEN EXCLUDED.status = 'succeeded'
                        THEN EXCLUDED.last_enriched_input_revision
                    ELSE enrichment.entity_state.last_enriched_input_revision
                END,
                last_source_updated_at = COALESCE(
                    EXCLUDED.last_source_updated_at,
                    enrichment.entity_state.last_source_updated_at
                ),
                model_or_rule_version = EXCLUDED.model_or_rule_version,
                status = EXCLUDED.status,
                error_message = EXCLUDED.error_message,
                enriched_at = CASE
                    WHEN EXCLUDED.status = 'succeeded' THEN EXCLUDED.enriched_at
                    ELSE enrichment.entity_state.enriched_at
                END,
                updated_at = EXCLUDED.updated_at
            """,
            (
                entity_type,
                entity_id,
                pipeline_name,
                project_id,
                revision,
                source_updated_at,
                model_or_rule_version,
                status,
                error_message,
                now,
                now,
            ),
        )

    def mark_conversation_enriched(
        self,
        ctx: ConversationContext,
        *,
        status: str,
        model_or_rule_version: str,
        error_message: Optional[str] = None,
    ) -> None:
        with self._cursor() as cur:
            self._upsert_entity_state(
                cur,
                entity_type="Conversation",
                entity_id=ctx.conversation_id,
                pipeline_name=CONVERSATION_ENRICHMENT_PIPELINE,
                project_id=ctx.project_id,
                revision=ctx.revision,
                source_updated_at=ctx.latest_source_updated_at
                if status == "succeeded"
                else None,
                model_or_rule_version=model_or_rule_version,
                status=status,
                error_message=error_message,
            )

    def get_stats(self) -> dict[str, Any]:
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT
                    COUNT(*) AS canonical_conversations,
                    COUNT(es.entity_id) FILTER (WHERE es.status = 'succeeded') AS enriched_conversations,
                    COUNT(es.entity_id) FILTER (WHERE es.status = 'failed') AS failed_conversations,
                    COUNT(*) FILTER (
                        WHERE es.entity_id IS NULL
                           OR c.revision > es.last_enriched_input_revision
                           OR (
                               es.last_source_updated_at IS NOT NULL
                               AND GREATEST(c.updated_at, COALESCE(msg_agg.max_msg_updated_at, c.updated_at)) > es.last_source_updated_at
                           )
                    ) AS pending_conversations
                FROM canonical.conversations c
                LEFT JOIN enrichment.entity_state es
                  ON es.entity_type = 'Conversation'
                 AND es.entity_id = c.id
                 AND es.pipeline_name = %s
                LEFT JOIN (
                    SELECT conversation_id, MAX(updated_at) AS max_msg_updated_at
                    FROM canonical.messages
                    GROUP BY conversation_id
                ) msg_agg ON msg_agg.conversation_id = c.id
                """,
                (CONVERSATION_ENRICHMENT_PIPELINE,),
            )
            conv_stats = dict(cur.fetchone() or {})

            cur.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE identity_type = 'person') AS person_identities,
                    COUNT(*) FILTER (WHERE identity_type = 'person' AND person_id IS NOT NULL) AS resolved_person_identities,
                    COUNT(*) FILTER (WHERE identity_type = 'person' AND person_id IS NULL) AS unresolved_person_identities
                FROM canonical.platform_identities
                """
            )
            id_stats = dict(cur.fetchone() or {})

            cur.execute("SELECT COUNT(*) AS cnt FROM canonical.people")
            people_cnt = int((cur.fetchone() or {}).get("cnt", 0))

            cur.execute("SELECT COUNT(*) AS cnt FROM enrichment.conversation_intents")
            ci_cnt = int((cur.fetchone() or {}).get("cnt", 0))

            cur.execute(
                """
                SELECT
                    COUNT(*) AS assessed,
                    COUNT(*) FILTER (WHERE is_spam = TRUE) AS spam_flagged
                FROM enrichment.conversation_assessments
                """
            )
            spam_stats = dict(cur.fetchone() or {})

            cur.execute("SELECT COUNT(*) AS cnt FROM enrichment.events")
            events_cnt = int((cur.fetchone() or {}).get("cnt", 0))

            cur.execute("SELECT COUNT(*) AS cnt FROM enrichment.conversation_events")
            ce_cnt = int((cur.fetchone() or {}).get("cnt", 0))

            cur.execute("SELECT COUNT(*) AS cnt FROM enrichment.reply_suggestions")
            rs_cnt = int((cur.fetchone() or {}).get("cnt", 0))

            cur.execute(
                """
                SELECT intent_id, COUNT(*) AS count
                FROM enrichment.conversation_intents
                GROUP BY intent_id
                ORDER BY count DESC, intent_id ASC
                """
            )
            intent_breakdown = {
                row["intent_id"]: int(row["count"]) for row in cur.fetchall()
            }

            return {
                "conversations": conv_stats,
                "identities": id_stats,
                "counts": {
                    "people": people_cnt,
                    "conversationIntents": ci_cnt,
                    "assessments": int(spam_stats.get("assessed", 0)),
                    "spamFlagged": int(spam_stats.get("spam_flagged", 0)),
                    "events": events_cnt,
                    "conversationEvents": ce_cnt,
                    "replySuggestions": rs_cnt,
                },
                "intentBreakdown": intent_breakdown,
            }
