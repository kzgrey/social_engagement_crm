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
    NOTIFICATION_ENRICHMENT_PIPELINE,
    PERSON_NAME_NORMALIZATION_PIPELINE,
    PERSON_RESOLUTION_PIPELINE,
    ActionAssessmentResult,
    ConversationContext,
    ConversationMessageRecord,
    ConversationParticipantRecord,
    EventCorrelationMatch,
    NotificationContext,
    PersonNameCandidate,
    PersonNameNormalizationResult,
    SpamAssessmentResult,
    UnresolvedIdentity,
    is_other_review_intent,
)
from kass_enricher.pipelines.event_correlator import normalize_event_name
from kass_enricher.pipelines.person_name_normalizer import (
    PERSON_NAME_NORMALIZER_VERSION,
    normalize_person_name_deterministic,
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
                **self.repair_split_connection_owner_identities(cur=cur),
                **self.merge_duplicate_events(cur=cur),
            }

    def repair_split_connection_owner_identities(
        self, *, cur: Any = None
    ) -> dict[str, int]:
        """Unify owner identities linked to the same PlatformConnection across separate Person rows."""

        def _run(c: Any) -> dict[str, int]:
            owner_people_merged = 0
            owner_identities_linked = 0
            c.execute(
                """
                SELECT DISTINCT
                    pc.project_id,
                    pc.platform_id,
                    pc.account_identity_id,
                    er.external_id AS conn_external_id
                FROM canonical.platform_connections pc
                LEFT JOIN canonical.external_references er
                  ON er.project_id = pc.project_id
                 AND er.platform_id = pc.platform_id
                 AND er.entity_type = 'PlatformConnection'
                 AND er.entity_id = pc.id
                """
            )
            conn_rows = c.fetchall()
            for crow in conn_rows:
                proj = crow["project_id"]
                plat = crow["platform_id"]
                acct_id = crow["account_identity_id"]
                conn_ext_id = (crow.get("conn_external_id") or "").strip()

                clauses = ["pi.id = %s"]
                params: list[Any] = [proj, plat, acct_id]
                if conn_ext_id:
                    clauses.append("pi.username = %s")
                    params.append(conn_ext_id)
                    clauses.append(
                        "SPLIT_PART(LOWER(RTRIM(SPLIT_PART(SPLIT_PART(TRIM(pi.profile_url), '?', 1), '#', 1), '/')), '/in/', 2) = %s"
                    )
                    params.append(conn_ext_id.lower())
                    clauses.append(
                        """EXISTS (
                            SELECT 1
                            FROM canonical.external_references er2
                            WHERE er2.project_id = pi.project_id
                              AND er2.platform_id = pi.platform_id
                              AND er2.entity_type = 'PlatformIdentity'
                              AND er2.entity_id = pi.id
                              AND er2.external_id = %s
                        )"""
                    )
                    params.append(conn_ext_id)

                c.execute(
                    f"""
                    SELECT
                        pi.id,
                        pi.person_id,
                        pi.display_name,
                        pi.vanity_name,
                        pi.username,
                        pi.profile_url,
                        p.name AS person_name
                    FROM canonical.platform_identities pi
                    LEFT JOIN canonical.people p ON p.id = pi.person_id
                    WHERE pi.project_id = %s
                      AND pi.platform_id = %s
                      AND ({" OR ".join(clauses)})
                    ORDER BY pi.id ASC
                    """,
                    params,
                )
                owner_idents = c.fetchall()
                if not owner_idents:
                    continue

                distinct_person_ids = [
                    r["person_id"] for r in owner_idents if r.get("person_id")
                ]
                if len(set(distinct_person_ids)) <= 1 and all(
                    r.get("person_id") for r in owner_idents
                ):
                    continue

                # Choose the best human-readable Person row (prefer multi-word display name over slug/ID)
                best_person_id: Optional[str] = None
                best_score = (-1, "")
                for r in owner_idents:
                    pid = r.get("person_id")
                    if not pid:
                        continue
                    pname = sanitize_display_name(r.get("person_name")) or ""
                    dname = sanitize_display_name(r.get("display_name")) or ""
                    candidate = dname or pname
                    score = (
                        2
                        if (" " in candidate and not is_url_like(candidate))
                        else (1 if candidate and not is_url_like(candidate) else 0)
                    )
                    if (score, candidate) > best_score:
                        best_score = (score, candidate)
                        best_person_id = pid

                if best_person_id is None:
                    continue

                # Promote cleaner display name onto the surviving Person if needed
                best_display: Optional[str] = None
                for r in owner_idents:
                    cand = sanitize_display_name(r.get("display_name"))
                    if cand and " " in cand and not is_url_like(cand):
                        best_display = cand
                        break
                if best_display:
                    c.execute(
                        """
                        UPDATE canonical.people
                        SET name = %s
                        WHERE id = %s
                          AND (name IS NULL OR TRIM(name) = '' OR POSITION(' ' IN TRIM(name)) = 0)
                        """,
                        (best_display, best_person_id),
                    )

                ident_ids = [r["id"] for r in owner_idents]
                c.execute(
                    """
                    UPDATE canonical.platform_identities
                    SET person_id = %s
                    WHERE id = ANY(%s)
                      AND (person_id IS NULL OR person_id <> %s)
                    """,
                    (best_person_id, ident_ids, best_person_id),
                )
                owner_identities_linked += c.rowcount or 0

                obsolete_person_ids = [
                    pid for pid in set(distinct_person_ids) if pid != best_person_id
                ]
                for old_pid in obsolete_person_ids:
                    c.execute(
                        "SELECT 1 FROM canonical.platform_identities WHERE person_id = %s LIMIT 1",
                        (old_pid,),
                    )
                    if c.fetchone() is None:
                        c.execute("DELETE FROM canonical.people WHERE id = %s", (old_pid,))
                        owner_people_merged += 1

            return {
                "owner_people_merged": owner_people_merged,
                "owner_identities_linked": owner_identities_linked,
            }

        if cur is not None:
            return _run(cur)
        with self._cursor() as managed_cur:
            return _run(managed_cur)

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
        limit_sql = ""
        if limit > 0:
            limit_sql = "LIMIT %s"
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
                {limit_sql}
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

            if matched_person is None and (identity.external_ids or identity.username):
                conn_lookup_ids = list(
                    dict.fromkeys(
                        [
                            *(identity.external_ids or ()),
                            *([identity.username] if identity.username else ()),
                        ]
                    )
                )
                cur.execute(
                    """
                    SELECT p.id, p.project_id, p.name
                    FROM canonical.external_references er
                    JOIN canonical.platform_connections pc
                      ON pc.id = er.entity_id
                    JOIN canonical.platform_identities owner_pi
                      ON owner_pi.id = pc.account_identity_id
                    JOIN canonical.people p
                      ON p.id = owner_pi.person_id
                    WHERE er.project_id = %s
                      AND er.platform_id = %s
                      AND er.entity_type = 'PlatformConnection'
                      AND er.external_id = ANY(%s)
                      AND owner_pi.person_id IS NOT NULL
                    LIMIT 1
                    """,
                    (row["project_id"], identity.platform_id, conn_lookup_ids),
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
                det_norm = normalize_person_name_deterministic(
                    display_name,
                    vanity_name=row["vanity_name"],
                    profile_url=row["profile_url"],
                    fallback_id=row["id"],
                )
                person = Person(
                    name=det_norm.cleaned_name or display_name,
                    project_id=row["project_id"],
                )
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

    def find_people_needing_name_normalization(
        self,
        *,
        project_id: Optional[str] = None,
        force: bool = False,
        limit: int = 0,
    ) -> list[PersonNameCandidate]:
        filters = ["COALESCE(pnn.assignment_source, '') <> 'human'"]
        params: list[Any] = [PERSON_NAME_NORMALIZATION_PIPELINE]
        if project_id:
            filters.append("p.project_id = %s")
            params.append(project_id)

        if not force:
            filters.append(
                """(
                    es.entity_id IS NULL
                    OR pnn.person_id IS NULL
                    OR (es.status = 'failed' AND es.updated_at < NOW() - INTERVAL '30 seconds')
                    OR (
                        COALESCE(NULLIF(TRIM(ident.display_name), ''), p.name) <> pnn.raw_name
                    )
                    OR (
                        pnn.assignment_source = 'rule'
                        AND pnn.model_or_rule_version <> %s
                    )
                )"""
            )
            params.append(PERSON_NAME_NORMALIZER_VERSION)

        where_sql = " AND ".join(filters)
        limit_sql = ""
        if limit > 0:
            limit_sql = "LIMIT %s"
            params.append(limit)

        with self._cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    p.id AS person_id,
                    p.project_id,
                    p.name AS current_name,
                    COALESCE(NULLIF(TRIM(ident.display_name), ''), p.name) AS raw_name,
                    ident.vanity_name,
                    ident.profile_url,
                    ident.username
                FROM canonical.people p
                LEFT JOIN LATERAL (
                    SELECT
                        pi.display_name,
                        pi.vanity_name,
                        pi.profile_url,
                        pi.username
                    FROM canonical.platform_identities pi
                    WHERE pi.person_id = p.id
                      AND pi.project_id = p.project_id
                    ORDER BY
                        CASE
                            WHEN pi.display_name IS NOT NULL
                             AND TRIM(pi.display_name) <> ''
                             AND LEFT(LOWER(TRIM(pi.display_name)), 4) <> 'http'
                            THEN 0 ELSE 1
                        END,
                        pi.id ASC
                    LIMIT 1
                ) ident ON TRUE
                LEFT JOIN enrichment.person_name_normalizations pnn
                  ON pnn.person_id = p.id
                LEFT JOIN enrichment.entity_state es
                  ON es.entity_type = 'Person'
                 AND es.entity_id = p.id
                 AND es.pipeline_name = %s
                WHERE {where_sql}
                ORDER BY CASE WHEN es.entity_id IS NULL THEN 0 ELSE 1 END, p.id ASC
                {limit_sql}
                """,
                params,
            )
            return [
                PersonNameCandidate(
                    person_id=row["person_id"],
                    project_id=row["project_id"],
                    raw_name=row["raw_name"] or row["current_name"],
                    current_name=row["current_name"],
                    vanity_name=row.get("vanity_name"),
                    profile_url=row.get("profile_url"),
                    username=row.get("username"),
                )
                for row in cur.fetchall()
            ]

    def apply_person_name_normalizations(
        self,
        results: list[PersonNameNormalizationResult],
    ) -> list[EnrichmentChange]:
        if not results:
            return []

        now = datetime.now(timezone.utc)
        emitted: list[EnrichmentChange] = []
        with self._cursor() as cur:
            for item in results:
                clean_name = (item.normalized_name or "").strip()
                if not clean_name:
                    continue

                cur.execute(
                    "SELECT assignment_source FROM enrichment.person_name_normalizations WHERE person_id = %s",
                    (item.person_id,),
                )
                existing_norm = cur.fetchone()
                if existing_norm and existing_norm.get("assignment_source") == "human":
                    continue

                cur.execute(
                    "SELECT name FROM canonical.people WHERE id = %s",
                    (item.person_id,),
                )
                prow = cur.fetchone()
                if prow is None:
                    continue

                prev_name = prow["name"]
                if prev_name != clean_name:
                    cur.execute(
                        "UPDATE canonical.people SET name = %s WHERE id = %s",
                        (clean_name, item.person_id),
                    )

                cur.execute(
                    """
                    INSERT INTO enrichment.person_name_normalizations (
                        person_id, project_id, raw_name, normalized_name,
                        first_name, last_name, stripped_extras,
                        assignment_source, confidence, model_or_rule_version, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (person_id) DO UPDATE SET
                        project_id = EXCLUDED.project_id,
                        raw_name = EXCLUDED.raw_name,
                        normalized_name = EXCLUDED.normalized_name,
                        first_name = EXCLUDED.first_name,
                        last_name = EXCLUDED.last_name,
                        stripped_extras = EXCLUDED.stripped_extras,
                        assignment_source = EXCLUDED.assignment_source,
                        confidence = EXCLUDED.confidence,
                        model_or_rule_version = EXCLUDED.model_or_rule_version,
                        updated_at = EXCLUDED.updated_at
                    WHERE enrichment.person_name_normalizations.assignment_source <> 'human'
                    """,
                    (
                        item.person_id,
                        item.project_id,
                        item.raw_name,
                        clean_name,
                        item.first_name,
                        item.last_name,
                        item.stripped_extras,
                        item.assignment_source.value,
                        item.confidence,
                        item.model_or_rule_version,
                        now,
                    ),
                )
                self._upsert_entity_state(
                    cur,
                    entity_type="Person",
                    entity_id=item.person_id,
                    pipeline_name=PERSON_NAME_NORMALIZATION_PIPELINE,
                    project_id=item.project_id,
                    revision=1,
                    source_updated_at=now,
                    model_or_rule_version=item.model_or_rule_version,
                    status="succeeded",
                )
                if prev_name != clean_name or existing_norm is None:
                    change = EnrichmentChange(
                        entity_type="Person",
                        entity_id=item.person_id,
                        enrichment_type=PERSON_NAME_NORMALIZATION_PIPELINE,
                        revision=self._next_change_revision(
                            cur, "Person", item.person_id
                        ),
                        input_revision=1,
                        assignment_source=item.assignment_source,
                        project_id=item.project_id,
                        confidence=item.confidence,
                        model_or_rule_version=item.model_or_rule_version,
                        evidence=f"'{prev_name}' -> '{clean_name}'",
                        occurred_at=now,
                    )
                    self._record_change(cur, change)
                    emitted.append(change)
        return emitted

    def find_conversations_needing_enrichment(
        self,
        *,
        project_id: Optional[str] = None,
        force: bool = False,
        limit: int = 50,
    ) -> list[ConversationContext]:
        filters = ["COALESCE(c.conversation_type, 'direct_message') = 'direct_message'"]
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

        cur.execute(
            """
            SELECT DISTINCT pi_all.id
            FROM canonical.platform_connections pc
            LEFT JOIN canonical.platform_identities pi_conn
              ON pi_conn.id = pc.account_identity_id
            LEFT JOIN canonical.external_references er
              ON er.project_id = pc.project_id
             AND er.platform_id = pc.platform_id
             AND er.entity_type = 'PlatformConnection'
             AND er.entity_id = pc.id
            JOIN canonical.platform_identities pi_all
              ON pi_all.project_id = pc.project_id
             AND (
                pi_all.id = pc.account_identity_id
                OR (pi_conn.person_id IS NOT NULL AND pi_all.person_id = pi_conn.person_id)
                OR (er.external_id IS NOT NULL AND pi_all.username = er.external_id)
             )
            WHERE pc.project_id = %s
            """,
            (conv["project_id"],),
        )
        owner_identity_ids = frozenset(r["id"] for r in cur.fetchall() if r.get("id"))

        return ConversationContext(
            conversation_id=conv["id"],
            project_id=conv["project_id"],
            platform_id=conv["platform_id"],
            subject=conv["subject"],
            revision=int(conv["revision"]),
            updated_at=conv["updated_at"],
            participants=participants,
            messages=messages,
            owner_identity_ids=owner_identity_ids,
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

    def record_action_assessment(
        self,
        *,
        conversation_id: str,
        project_id: str,
        input_revision: int,
        action: ActionAssessmentResult,
        source: AssignmentSource,
        model_or_rule_version: str,
    ) -> EnrichmentChange | None:
        now = datetime.now(timezone.utc)
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT
                    action_owner,
                    action_status,
                    action_summary,
                    action_evidence_message_id,
                    last_message_direction,
                    action_assignment_source
                FROM enrichment.conversation_assessments
                WHERE conversation_id = %s
                """,
                (conversation_id,),
            )
            existing = cur.fetchone()
            if existing is not None:
                if (
                    existing.get("action_assignment_source") == AssignmentSource.HUMAN.value
                    and source != AssignmentSource.HUMAN
                ):
                    return None
                if (
                    existing.get("action_owner") == action.action_owner
                    and existing.get("action_status") == action.action_status
                    and existing.get("action_summary") == action.action_summary
                    and existing.get("action_evidence_message_id") == action.action_evidence_message_id
                    and existing.get("last_message_direction") == action.last_message_direction
                    and existing.get("action_assignment_source") == source.value
                ):
                    return None

            cur.execute(
                """
                INSERT INTO enrichment.conversation_assessments (
                    conversation_id, project_id, is_spam, spam_assignment_source,
                    input_revision, model_or_rule_version, assessed_at, updated_at,
                    action_owner, action_status, action_summary, action_evidence_message_id,
                    action_due_at, last_message_direction, action_assignment_source,
                    action_confidence, action_updated_at
                )
                VALUES (%s, %s, FALSE, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (conversation_id) DO UPDATE SET
                    action_owner = EXCLUDED.action_owner,
                    action_status = EXCLUDED.action_status,
                    action_summary = EXCLUDED.action_summary,
                    action_evidence_message_id = EXCLUDED.action_evidence_message_id,
                    action_due_at = EXCLUDED.action_due_at,
                    last_message_direction = EXCLUDED.last_message_direction,
                    action_assignment_source = EXCLUDED.action_assignment_source,
                    action_confidence = EXCLUDED.action_confidence,
                    action_updated_at = EXCLUDED.action_updated_at,
                    updated_at = EXCLUDED.updated_at
                """,
                (
                    conversation_id,
                    project_id,
                    source.value,
                    input_revision,
                    model_or_rule_version,
                    now,
                    now,
                    action.action_owner,
                    action.action_status,
                    action.action_summary,
                    action.action_evidence_message_id,
                    action.action_due_at,
                    action.last_message_direction,
                    source.value,
                    action.confidence,
                    now,
                ),
            )
            change = EnrichmentChange(
                entity_type="Conversation",
                entity_id=conversation_id,
                enrichment_type="action_assessment",
                revision=self._next_change_revision(
                    cur, "Conversation", conversation_id
                ),
                input_revision=input_revision,
                assignment_source=source,
                project_id=project_id,
                confidence=action.confidence,
                model_or_rule_version=model_or_rule_version,
                evidence=action.action_summary,
                occurred_at=now,
            )
            self._record_change(cur, change)
            return change

    def merge_duplicate_events(self, *, cur: Any = None) -> dict[str, int]:
        """Collapse duplicate enrichment.events rows that share a normalized_name within a project."""

        def _run(c: Any) -> dict[str, int]:
            events_merged = 0
            c.execute(
                """
                SELECT id, project_id, name, organization, location, normalized_name
                FROM enrichment.events
                ORDER BY created_at ASC, id ASC
                """
            )
            rows = c.fetchall()
            canonical_by_key: dict[tuple[str, str], dict[str, Any]] = {}
            for row in rows:
                canon_name, norm_key, resolved_org = normalize_event_name(
                    row["name"], row.get("organization")
                )
                if not norm_key:
                    continue
                if row.get("normalized_name") != norm_key or (
                    resolved_org and not row.get("organization")
                ):
                    c.execute(
                        """
                        UPDATE enrichment.events
                        SET normalized_name = %s,
                            organization = COALESCE(organization, %s)
                        WHERE id = %s
                        """,
                        (norm_key, resolved_org, row["id"]),
                    )
                raw_alias = " ".join((row["name"] or "").split()).strip().lower()
                group_key = (row["project_id"], norm_key)
                keeper = canonical_by_key.get(group_key)
                if keeper is None:
                    canonical_by_key[group_key] = row
                    target_id = row["id"]
                else:
                    target_id = keeper["id"]
                    c.execute(
                        """
                        INSERT INTO enrichment.conversation_events (
                            conversation_id, event_id, project_id, assignment_source,
                            confidence, evidence, input_revision, model_or_rule_version, assigned_at
                        )
                        SELECT
                            conversation_id, %s, project_id, assignment_source,
                            confidence, evidence, input_revision, model_or_rule_version, assigned_at
                        FROM enrichment.conversation_events
                        WHERE event_id = %s
                        ON CONFLICT (conversation_id, event_id) DO NOTHING
                        """,
                        (target_id, row["id"]),
                    )
                    c.execute(
                        "DELETE FROM enrichment.conversation_events WHERE event_id = %s",
                        (row["id"],),
                    )
                    c.execute(
                        "UPDATE enrichment.event_aliases SET event_id = %s WHERE event_id = %s",
                        (target_id, row["id"]),
                    )
                    c.execute("DELETE FROM enrichment.events WHERE id = %s", (row["id"],))
                    events_merged += 1

                for alias_val in {raw_alias, norm_key}:
                    if alias_val:
                        c.execute(
                            """
                            INSERT INTO enrichment.event_aliases (project_id, normalized_alias, event_id)
                            VALUES (%s, %s, %s)
                            ON CONFLICT (project_id, normalized_alias) DO NOTHING
                            """,
                            (row["project_id"], alias_val, target_id),
                        )

            return {"events_merged": events_merged}

        if cur is not None:
            return _run(cur)
        with self._cursor() as managed_cur:
            return _run(managed_cur)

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
        raw_name = " ".join((match.name or "").split()).strip()
        canon_name, norm_key, resolved_org = normalize_event_name(
            raw_name, match.organization
        )
        if not canon_name or not norm_key:
            return None

        raw_alias = raw_name.lower()
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT e.id
                FROM enrichment.event_aliases ea
                JOIN enrichment.events e ON e.id = ea.event_id
                WHERE ea.project_id = %s
                  AND ea.normalized_alias = ANY(%s)
                LIMIT 1
                """,
                (project_id, [raw_alias, norm_key]),
            )
            ev_row = cur.fetchone()
            if ev_row is None:
                cur.execute(
                    """
                    SELECT id
                    FROM enrichment.events
                    WHERE project_id = %s
                      AND (normalized_name = %s OR LOWER(TRIM(name)) = ANY(%s))
                    LIMIT 1
                    """,
                    (project_id, norm_key, [raw_alias, norm_key, canon_name.lower()]),
                )
                ev_row = cur.fetchone()

            if ev_row is not None:
                event_id = ev_row["id"]
                cur.execute(
                    """
                    UPDATE enrichment.events
                    SET normalized_name = COALESCE(normalized_name, %s),
                        organization = COALESCE(organization, %s),
                        location = COALESCE(location, %s),
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (norm_key, resolved_org, match.location, now, event_id),
                )
            else:
                event_id = str(uuid.uuid4())
                cur.execute(
                    """
                    INSERT INTO enrichment.events (
                        id, project_id, name, normalized_name, organization, location, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        event_id,
                        project_id,
                        canon_name,
                        norm_key,
                        resolved_org,
                        match.location,
                        now,
                        now,
                    ),
                )

            for alias_val in {raw_alias, norm_key}:
                if alias_val:
                    cur.execute(
                        """
                        INSERT INTO enrichment.event_aliases (project_id, normalized_alias, event_id)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (project_id, normalized_alias) DO NOTHING
                        """,
                        (project_id, alias_val, event_id),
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

    def find_notifications_needing_enrichment(
        self,
        *,
        project_id: Optional[str] = None,
        force: bool = False,
        limit: int = 50,
    ) -> list[NotificationContext]:
        filters = ["1=1"]
        params: list[Any] = [NOTIFICATION_ENRICHMENT_PIPELINE]
        if project_id:
            filters.append("n.project_id = %s")
            params.append(project_id)
        if not force:
            filters.append(
                """(
                    es.entity_id IS NULL
                    OR n.revision > es.last_enriched_input_revision
                    OR (
                        es.last_source_updated_at IS NOT NULL
                        AND GREATEST(
                            COALESCE(n.updated_at, n.created_at),
                            COALESCE(rc.updated_at, COALESCE(n.updated_at, n.created_at))
                        ) > es.last_source_updated_at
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
                SELECT n.id
                FROM canonical.notifications n
                LEFT JOIN enrichment.entity_state es
                  ON es.entity_type = 'Notification'
                 AND es.entity_id = n.id
                 AND es.pipeline_name = %s
                LEFT JOIN canonical.conversations rc
                  ON n.related_object_type = 'Conversation'
                 AND rc.id = n.related_object_id
                WHERE {where_sql}
                ORDER BY CASE WHEN es.entity_id IS NULL THEN 0 ELSE 1 END,
                         GREATEST(COALESCE(n.updated_at, n.created_at), COALESCE(rc.updated_at, n.created_at)) DESC,
                         n.id ASC
                {limit_sql}
                """,
                params,
            )
            notif_ids = [row["id"] for row in cur.fetchall()]
            return [
                ctx
                for nid in notif_ids
                if (ctx := self._load_notification_context(cur, nid)) is not None
            ]

    def get_notification_context(
        self, notification_id: str
    ) -> Optional[NotificationContext]:
        with self._cursor() as cur:
            return self._load_notification_context(cur, notification_id)

    def _load_notification_context(
        self, cur: Any, notification_id: str
    ) -> Optional[NotificationContext]:
        cur.execute(
            """
            SELECT
                n.id,
                n.project_id,
                COALESCE(pi_rec.platform_id, 'linkedin') AS platform_id,
                n.recipient_identity_id,
                n.actor_identity_id,
                n.type,
                n.related_object_type,
                n.related_object_id,
                n.summary,
                n.target_url,
                COALESCE(n.revision, 1) AS revision,
                COALESCE(n.updated_at, n.created_at) AS updated_at,
                n.created_at,
                n.read_at,
                pi_act.display_name AS actor_display_name,
                pi_act.vanity_name AS actor_vanity_name,
                pi_act.profile_url AS actor_profile_url,
                rc.subject AS related_conversation_subject,
                rc.updated_at AS related_conversation_updated_at
            FROM canonical.notifications n
            LEFT JOIN canonical.platform_identities pi_rec
              ON pi_rec.id = n.recipient_identity_id
            LEFT JOIN canonical.platform_identities pi_act
              ON pi_act.id = n.actor_identity_id
            LEFT JOIN canonical.conversations rc
              ON n.related_object_type = 'Conversation'
             AND rc.id = n.related_object_id
            WHERE n.id = %s
            """,
            (notification_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None

        related_post_content: Optional[str] = None
        mentioned_names: list[str] = []
        if row.get("related_object_type") == "Conversation" and row.get("related_object_id") and row.get("related_conversation_updated_at") is not None:
            cur.execute(
                """
                SELECT m.id, m.type, m.content, COALESCE(pi.display_name, pi.vanity_name) AS author_name
                FROM canonical.messages m
                LEFT JOIN canonical.platform_identities pi ON pi.id = m.author_identity_id
                WHERE m.conversation_id = %s
                ORDER BY m.created_at ASC, m.id ASC
                """,
                (row["related_object_id"],),
            )
            msg_rows = cur.fetchall()
            if msg_rows:
                parts = []
                msg_ids = []
                for mr in msg_rows:
                    msg_ids.append(mr["id"])
                    author = mr.get("author_name") or "Author"
                    parts.append(f"[{mr['type']}] {author}: {mr['content']}")
                related_post_content = "\n".join(parts)
                cur.execute(
                    """
                    SELECT DISTINCT COALESCE(pi.display_name, mn.mention_text) AS name
                    FROM canonical.mentions mn
                    LEFT JOIN canonical.platform_identities pi ON pi.id = mn.mentioned_identity_id
                    WHERE mn.message_id = ANY(%s)
                    """,
                    (msg_ids,),
                )
                mentioned_names = [r["name"] for r in cur.fetchall() if r.get("name")]

        return NotificationContext(
            notification_id=row["id"],
            project_id=row["project_id"],
            platform_id=row["platform_id"],
            recipient_identity_id=row["recipient_identity_id"],
            actor_identity_id=row.get("actor_identity_id"),
            actor_display_name=row.get("actor_display_name"),
            actor_vanity_name=row.get("actor_vanity_name"),
            actor_profile_url=row.get("actor_profile_url"),
            notification_type=row["type"],
            summary=row.get("summary"),
            target_url=row.get("target_url"),
            related_object_type=row.get("related_object_type"),
            related_object_id=row.get("related_object_id"),
            related_conversation_subject=row.get("related_conversation_subject"),
            related_post_content=related_post_content,
            related_conversation_updated_at=row.get("related_conversation_updated_at"),
            mentioned_names=tuple(mentioned_names),
            revision=int(row["revision"]),
            updated_at=row["updated_at"],
            created_at=row["created_at"],
            read_at=row.get("read_at"),
        )

    def assign_notification_intent(
        self,
        *,
        notification_id: str,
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
            cur.execute("SELECT id, enabled FROM enrichment.intents WHERE id = %s", (intent_id,))
            intent_row = cur.fetchone()
            if intent_row is None or not intent_row["enabled"]:
                raise ValueError(f"Intent '{intent_id}' is missing or disabled")

            cur.execute(
                """
                SELECT assignment_source, confidence, evidence, llm_description
                FROM enrichment.notification_intents
                WHERE notification_id = %s AND intent_id = %s
                """,
                (notification_id, intent_id),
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
                    UPDATE enrichment.notification_intents
                    SET assignment_source = %s,
                        confidence = %s,
                        evidence = %s,
                        llm_description = %s,
                        input_revision = %s,
                        model_or_rule_version = %s,
                        updated_at = %s
                    WHERE notification_id = %s AND intent_id = %s
                    """,
                    (
                        source.value,
                        confidence,
                        evidence,
                        stored_llm_desc,
                        input_revision,
                        model_or_rule_version,
                        now,
                        notification_id,
                        intent_id,
                    ),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO enrichment.notification_intents (
                        notification_id, intent_id, project_id, assignment_source,
                        confidence, evidence, llm_description, input_revision,
                        model_or_rule_version, assigned_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        notification_id,
                        intent_id,
                        project_id,
                        source.value,
                        confidence,
                        evidence,
                        stored_llm_desc,
                        input_revision,
                        model_or_rule_version,
                        now,
                        now,
                    ),
                )
            change = EnrichmentChange(
                entity_type="Notification",
                entity_id=notification_id,
                enrichment_type="intent",
                revision=self._next_change_revision(cur, "Notification", notification_id),
                input_revision=input_revision,
                assignment_source=source,
                project_id=project_id,
                confidence=confidence,
                model_or_rule_version=model_or_rule_version,
                evidence=stored_llm_desc or evidence,
                occurred_at=now,
            )
            self._record_change(cur, change)
            return change

    def sync_non_human_notification_intents(
        self,
        *,
        notification_id: str,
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
                    DELETE FROM enrichment.notification_intents
                    WHERE notification_id = %s
                      AND assignment_source <> %s
                      AND NOT (intent_id = ANY(%s))
                    RETURNING intent_id
                    """,
                    (notification_id, AssignmentSource.HUMAN.value, keep_intent_ids),
                )
            else:
                cur.execute(
                    """
                    DELETE FROM enrichment.notification_intents
                    WHERE notification_id = %s
                      AND assignment_source <> %s
                    RETURNING intent_id
                    """,
                    (notification_id, AssignmentSource.HUMAN.value),
                )
            removed_rows = cur.fetchall()
            changes: list[EnrichmentChange] = []
            for row in removed_rows:
                change = EnrichmentChange(
                    entity_type="Notification",
                    entity_id=notification_id,
                    enrichment_type="intent",
                    revision=self._next_change_revision(cur, "Notification", notification_id),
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

    def record_notification_assessment(
        self,
        *,
        notification_id: str,
        project_id: str,
        input_revision: int,
        spam: SpamAssessmentResult,
        action: ActionAssessmentResult,
        source: AssignmentSource,
        model_or_rule_version: str,
    ) -> list[EnrichmentChange]:
        now = datetime.now(timezone.utc)
        with self._cursor() as cur:
            cur.execute(
                """
                SELECT
                    is_spam, spam_confidence, spam_reason, spam_assignment_source,
                    action_owner, action_status, action_summary,
                    action_assignment_source, action_confidence
                FROM enrichment.notification_assessments
                WHERE notification_id = %s
                """,
                (notification_id,),
            )
            existing = cur.fetchone()
            spam_src = source
            action_src = source
            if existing is not None:
                if (
                    existing.get("spam_assignment_source") == AssignmentSource.HUMAN.value
                    and source != AssignmentSource.HUMAN
                ):
                    spam = SpamAssessmentResult(
                        is_spam=bool(existing["is_spam"]),
                        confidence=existing.get("spam_confidence"),
                        reason=existing.get("spam_reason"),
                    )
                    spam_src = AssignmentSource.HUMAN
                if (
                    existing.get("action_assignment_source") == AssignmentSource.HUMAN.value
                    and source != AssignmentSource.HUMAN
                ):
                    action = ActionAssessmentResult(
                        action_owner=existing.get("action_owner") or "none",
                        action_status=existing.get("action_status") or "no_action",
                        action_summary=existing.get("action_summary"),
                        confidence=existing.get("action_confidence"),
                    )
                    action_src = AssignmentSource.HUMAN

            spam_unchanged = (
                existing is not None
                and bool(existing["is_spam"]) == spam.is_spam
                and existing.get("spam_assignment_source") == spam_src.value
                and existing.get("spam_confidence") == spam.confidence
                and existing.get("spam_reason") == spam.reason
            )
            action_unchanged = (
                existing is not None
                and existing.get("action_owner") == action.action_owner
                and existing.get("action_status") == action.action_status
                and existing.get("action_summary") == action.action_summary
                and existing.get("action_assignment_source") == action_src.value
            )
            if spam_unchanged and action_unchanged:
                return []

            cur.execute(
                """
                INSERT INTO enrichment.notification_assessments (
                    notification_id, project_id, is_spam, spam_confidence, spam_reason,
                    spam_assignment_source, action_owner, action_status, action_summary,
                    action_due_at, action_assignment_source, action_confidence,
                    action_updated_at, input_revision, model_or_rule_version,
                    assessed_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (notification_id) DO UPDATE SET
                    is_spam = EXCLUDED.is_spam,
                    spam_confidence = EXCLUDED.spam_confidence,
                    spam_reason = EXCLUDED.spam_reason,
                    spam_assignment_source = EXCLUDED.spam_assignment_source,
                    action_owner = EXCLUDED.action_owner,
                    action_status = EXCLUDED.action_status,
                    action_summary = EXCLUDED.action_summary,
                    action_due_at = EXCLUDED.action_due_at,
                    action_assignment_source = EXCLUDED.action_assignment_source,
                    action_confidence = EXCLUDED.action_confidence,
                    action_updated_at = EXCLUDED.action_updated_at,
                    input_revision = EXCLUDED.input_revision,
                    model_or_rule_version = EXCLUDED.model_or_rule_version,
                    updated_at = EXCLUDED.updated_at
                """,
                (
                    notification_id,
                    project_id,
                    spam.is_spam,
                    spam.confidence,
                    spam.reason,
                    spam_src.value,
                    action.action_owner,
                    action.action_status,
                    action.action_summary,
                    action.action_due_at,
                    action_src.value,
                    action.confidence,
                    now,
                    input_revision,
                    model_or_rule_version,
                    now,
                    now,
                ),
            )
            emitted: list[EnrichmentChange] = []
            if not spam_unchanged:
                ch = EnrichmentChange(
                    entity_type="Notification",
                    entity_id=notification_id,
                    enrichment_type="spam_assessment",
                    revision=self._next_change_revision(cur, "Notification", notification_id),
                    input_revision=input_revision,
                    assignment_source=spam_src,
                    project_id=project_id,
                    confidence=spam.confidence,
                    model_or_rule_version=model_or_rule_version,
                    evidence=spam.reason,
                    occurred_at=now,
                )
                self._record_change(cur, ch)
                emitted.append(ch)
            if not action_unchanged:
                ch = EnrichmentChange(
                    entity_type="Notification",
                    entity_id=notification_id,
                    enrichment_type="action_assessment",
                    revision=self._next_change_revision(cur, "Notification", notification_id),
                    input_revision=input_revision,
                    assignment_source=action_src,
                    project_id=project_id,
                    confidence=action.confidence,
                    model_or_rule_version=model_or_rule_version,
                    evidence=action.action_summary,
                    occurred_at=now,
                )
                self._record_change(cur, ch)
                emitted.append(ch)
            return emitted

    def mark_notification_enriched(
        self,
        ctx: NotificationContext,
        *,
        status: str,
        model_or_rule_version: str,
        error_message: Optional[str] = None,
    ) -> None:
        with self._cursor() as cur:
            self._upsert_entity_state(
                cur,
                entity_type="Notification",
                entity_id=ctx.notification_id,
                pipeline_name=NOTIFICATION_ENRICHMENT_PIPELINE,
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
                WHERE COALESCE(c.conversation_type, 'direct_message') = 'direct_message'
                """,
                (CONVERSATION_ENRICHMENT_PIPELINE,),
            )
            conv_stats = dict(cur.fetchone() or {})

            cur.execute(
                """
                SELECT
                    COUNT(*) AS canonical_notifications,
                    COUNT(es.entity_id) FILTER (WHERE es.status = 'succeeded') AS enriched_notifications,
                    COUNT(es.entity_id) FILTER (WHERE es.status = 'failed') AS failed_notifications,
                    COUNT(*) FILTER (
                        WHERE es.entity_id IS NULL
                           OR COALESCE(n.revision, 1) > es.last_enriched_input_revision
                           OR (
                               es.last_source_updated_at IS NOT NULL
                               AND GREATEST(
                                   COALESCE(n.updated_at, n.created_at),
                                   COALESCE(rc.updated_at, COALESCE(n.updated_at, n.created_at))
                               ) > es.last_source_updated_at
                           )
                    ) AS pending_notifications
                FROM canonical.notifications n
                LEFT JOIN enrichment.entity_state es
                  ON es.entity_type = 'Notification'
                 AND es.entity_id = n.id
                 AND es.pipeline_name = %s
                LEFT JOIN canonical.conversations rc
                  ON n.related_object_type = 'Conversation'
                 AND rc.id = n.related_object_id
                """,
                (NOTIFICATION_ENRICHMENT_PIPELINE,),
            )
            notif_stats = dict(cur.fetchone() or {})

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

            cur.execute("SELECT COUNT(*) AS cnt FROM enrichment.notification_intents")
            ni_cnt = int((cur.fetchone() or {}).get("cnt", 0))

            cur.execute("SELECT COUNT(*) AS cnt FROM enrichment.notification_assessments")
            na_cnt = int((cur.fetchone() or {}).get("cnt", 0))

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
                "notifications": notif_stats,
                "identities": id_stats,
                "counts": {
                    "people": people_cnt,
                    "conversationIntents": ci_cnt,
                    "notificationIntents": ni_cnt,
                    "notificationAssessments": na_cnt,
                    "assessments": int(spam_stats.get("assessed", 0)),
                    "spamFlagged": int(spam_stats.get("spam_flagged", 0)),
                    "events": events_cnt,
                    "conversationEvents": ce_cnt,
                    "replySuggestions": rs_cnt,
                },
                "intentBreakdown": intent_breakdown,
            }
