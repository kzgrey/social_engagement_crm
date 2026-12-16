from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
import io
import json
import logging
import re
from pathlib import Path
from typing import Any, Optional

import httpx

from kass_canonical import Intent
from kass_contracts import AssignmentSource, normalize_linkedin_profile_url, sanitize_display_name
from kass_enricher.models import (
    DEFAULT_INTENTS,
    VALID_ACTION_OWNERS,
    VALID_ACTION_STATUSES,
    ActionAssessmentResult,
    ConversationContext,
    SpamAssessmentResult,
)
from kass_enricher.one_liners import (
    ConversationIntentDetail,
    _normalize_handle,
    _resolve_recipient_record,
)
from kass_enricher.openai_client import (
    OpenAIConfig,
    _clamp_confidence,
    _strip_json_fences,
    post_openai_chat_completion,
)
from kass_enricher.postgres_repository import PostgresEnrichmentRepository


logger = logging.getLogger(__name__)

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)


@dataclass(frozen=True)
class ConversationAuditTarget:
    conversation_id: str
    suspected_issue: Optional[str] = None


@dataclass(frozen=True)
class ConversationAuditSnapshot:
    ctx: ConversationContext
    thread_external_namespace: Optional[str] = None
    thread_external_id: Optional[str] = None
    message_types: tuple[str, ...] = ()
    participants_detail: tuple[dict[str, Any], ...] = ()
    account_identity_ids: frozenset[str] = field(default_factory=frozenset)
    account_person_ids: frozenset[str] = field(default_factory=frozenset)
    account_handles: frozenset[str] = field(default_factory=frozenset)
    account_names: frozenset[str] = field(default_factory=frozenset)
    is_spam: bool = False
    spam_confidence: Optional[float] = None
    spam_reason: Optional[str] = None
    spam_assignment_source: Optional[str] = None
    action_owner: Optional[str] = None
    action_status: Optional[str] = None
    action_summary: Optional[str] = None
    action_evidence_message_id: Optional[str] = None
    last_message_direction: Optional[str] = None
    action_assignment_source: Optional[str] = None
    action_confidence: Optional[float] = None
    intents: tuple[ConversationIntentDetail, ...] = ()
    events: tuple[str, ...] = ()
    latest_reply_draft: Optional[str] = None
    suspected_issue: Optional[str] = None


@dataclass(frozen=True)
class ConversationAuditFinding:
    category: str
    severity: str
    verdict: str
    summary: str
    evidence_message_ids: tuple[str, ...] = ()
    evidence_quotes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "severity": self.severity,
            "verdict": self.verdict,
            "summary": self.summary,
            "evidence_message_ids": list(self.evidence_message_ids),
            "evidence_quotes": list(self.evidence_quotes),
        }


@dataclass(frozen=True)
class AuditCorrectionProposal:
    action_owner: Optional[str] = None
    action_status: Optional[str] = None
    action_summary: Optional[str] = None
    clear_action_summary: bool = False
    action_evidence_message_id: Optional[str] = None
    add_intent_ids: tuple[str, ...] = ()
    remove_intent_ids: tuple[str, ...] = ()
    is_spam: Optional[bool] = None
    rationale: Optional[str] = None

    @property
    def has_changes(self) -> bool:
        return any(
            (
                self.action_owner is not None,
                self.action_status is not None,
                self.action_summary is not None,
                self.clear_action_summary,
                bool(self.add_intent_ids),
                bool(self.remove_intent_ids),
                self.is_spam is not None,
            )
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_owner": self.action_owner,
            "action_status": self.action_status,
            "action_summary": self.action_summary,
            "clear_action_summary": self.clear_action_summary,
            "action_evidence_message_id": self.action_evidence_message_id,
            "add_intent_ids": list(self.add_intent_ids),
            "remove_intent_ids": list(self.remove_intent_ids),
            "is_spam": self.is_spam,
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class ConversationAuditReport:
    conversation_id: str
    project_id: str
    subject: Optional[str]
    source_namespace: Optional[str]
    thread_external_id: Optional[str]
    message_types: tuple[str, ...]
    recipient_name: str
    recipient_profile_url: Optional[str]
    suspected_issue: Optional[str]
    verdict: str
    specific_issue: str
    findings: tuple[ConversationAuditFinding, ...]
    proposed_correction: AuditCorrectionProposal
    current_analysis: dict[str, Any]
    reprocessed: bool = False
    applied: bool = False
    model_used: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "project_id": self.project_id,
            "subject": self.subject,
            "source_namespace": self.source_namespace,
            "thread_external_id": self.thread_external_id,
            "message_types": list(self.message_types),
            "recipient_name": self.recipient_name,
            "recipient_profile_url": self.recipient_profile_url,
            "suspected_issue": self.suspected_issue,
            "verdict": self.verdict,
            "specific_issue": self.specific_issue,
            "findings": [f.to_dict() for f in self.findings],
            "proposed_correction": self.proposed_correction.to_dict(),
            "current_analysis": self.current_analysis,
            "reprocessed": self.reprocessed,
            "applied": self.applied,
            "model_used": self.model_used,
        }


def parse_audit_targets_text(raw_text: str) -> list[ConversationAuditTarget]:
    """Parse conversation IDs and optional suspected issues from Markdown table, JSON, CSV, or lines."""
    text = (raw_text or "").strip()
    if not text:
        return []

    if text[0] in "[{":
        try:
            data = json.loads(text)
            targets: list[ConversationAuditTarget] = []
            if isinstance(data, dict):
                for cid, issue in data.items():
                    targets.append(
                        ConversationAuditTarget(
                            conversation_id=str(cid).strip(),
                            suspected_issue=str(issue).strip() or None,
                        )
                    )
                return [t for t in targets if t.conversation_id]
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, str):
                        cid = item.strip().strip("`")
                        if cid:
                            targets.append(ConversationAuditTarget(conversation_id=cid))
                    elif isinstance(item, dict):
                        cid = str(
                            item.get("conversation_id")
                            or item.get("id")
                            or item.get("conv")
                            or ""
                        ).strip().strip("`")
                        issue = item.get("suspected_issue") or item.get("issue")
                        if cid:
                            targets.append(
                                ConversationAuditTarget(
                                    conversation_id=cid,
                                    suspected_issue=str(issue).strip() if issue else None,
                                )
                            )
                return targets
        except json.JSONDecodeError:
            pass

    targets_by_id: dict[str, ConversationAuditTarget] = {}
    lines = text.splitlines()
    # Try CSV if comma header looks like conversation_id
    if "," in lines[0] and not lines[0].lstrip().startswith("|"):
        first_lower = lines[0].lower()
        if "conversation" in first_lower or "conv" in first_lower or _UUID_RE.search(lines[0]):
            reader = csv.reader(io.StringIO(text))
            for idx, row in enumerate(reader):
                if not row:
                    continue
                col0 = row[0].strip().strip("`")
                if idx == 0 and not _UUID_RE.search(col0) and ("id" in col0.lower() or "conv" in col0.lower()):
                    continue
                if col0:
                    issue = row[1].strip() if len(row) > 1 and row[1].strip() else None
                    targets_by_id[col0] = ConversationAuditTarget(col0, issue)
            if targets_by_id:
                return list(targets_by_id.values())

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        # Markdown table row: | `uuid` | Suspected issue |
        if "|" in stripped:
            cells = [c.strip().strip("`").strip() for c in stripped.strip("|").split("|")]
            if not cells or all(set(c) <= {"-", ":"} for c in cells):
                continue
            m = _UUID_RE.search(cells[0]) if cells else None
            if m:
                cid = m.group(0)
                issue = cells[1] if len(cells) > 1 and cells[1] else None
                targets_by_id[cid] = ConversationAuditTarget(cid, issue)
            continue

        # Key=Value or Key\tValue or Key: Value or bare UUID
        m = _UUID_RE.search(stripped)
        if m:
            cid = m.group(0)
            remainder = stripped.replace(f"`{cid}`", "").replace(cid, "", 1).lstrip(" \t:=|-")
            targets_by_id[cid] = ConversationAuditTarget(cid, remainder.strip() or None)
        elif not stripped.startswith("#"):
            parts = stripped.split(None, 1)
            cid = parts[0].strip("`")
            issue = parts[1].strip() if len(parts) > 1 else None
            if cid:
                targets_by_id[cid] = ConversationAuditTarget(cid, issue)

    return list(targets_by_id.values())


def load_audit_targets(
    *,
    conversation_ids: list[str] | None = None,
    issue_overrides: list[str] | None = None,
    input_file: Path | None = None,
) -> list[ConversationAuditTarget]:
    ordered: dict[str, ConversationAuditTarget] = {}
    if input_file is not None:
        raw = input_file.read_text(encoding="utf-8")
        for tgt in parse_audit_targets_text(raw):
            ordered[tgt.conversation_id] = tgt

    for raw_cid in conversation_ids or []:
        cid = raw_cid.strip().strip("`")
        if cid and cid not in ordered:
            ordered[cid] = ConversationAuditTarget(conversation_id=cid)

    for raw_spec in issue_overrides or []:
        if "=" in raw_spec:
            cid_part, issue_part = raw_spec.split("=", 1)
        elif ":" in raw_spec:
            cid_part, issue_part = raw_spec.split(":", 1)
        else:
            cid_part, issue_part = raw_spec, ""
        cid = cid_part.strip().strip("`")
        issue = issue_part.strip() or None
        if cid:
            ordered[cid] = ConversationAuditTarget(conversation_id=cid, suspected_issue=issue)

    return list(ordered.values())


def _resolve_recipient_for_snapshot(snap: ConversationAuditSnapshot) -> tuple[str, Optional[str]]:
    # Build minimal OneLinerInput-compatible shim using OneLiners recipient resolution
    from kass_enricher.one_liners import ConversationOneLinerInput

    shim = ConversationOneLinerInput(
        ctx=snap.ctx,
        account_identity_ids=set(snap.account_identity_ids),
        account_person_ids=set(snap.account_person_ids),
        account_handles=set(snap.account_handles),
        account_names=set(snap.account_names),
    )
    name, url, _, _ = _resolve_recipient_record(shim)
    return name, url


def _load_owner_sets_by_project(cur: Any) -> dict[str, dict[str, set[str]]]:
    cur.execute(
        """
        SELECT
            pc.project_id,
            pc.platform_id,
            pc.account_identity_id,
            er.external_id AS conn_external_id,
            pi.person_id AS acct_person_id,
            pi.display_name AS acct_display_name,
            pi.vanity_name AS acct_vanity_name,
            pi.profile_url AS acct_profile_url,
            p.name AS acct_person_name
        FROM canonical.platform_connections pc
        LEFT JOIN canonical.platform_identities pi ON pi.id = pc.account_identity_id
        LEFT JOIN canonical.people p ON p.id = pi.person_id
        LEFT JOIN canonical.external_references er
          ON er.project_id = pc.project_id
         AND er.platform_id = pc.platform_id
         AND er.entity_type = 'PlatformConnection'
         AND er.entity_id = pc.id
        """
    )
    out: dict[str, dict[str, set[str]]] = {}
    conn_ext_ids: dict[str, set[str]] = {}
    for row in cur.fetchall():
        proj = row["project_id"]
        bucket = out.setdefault(
            proj,
            {"ident_ids": set(), "person_ids": set(), "handles": set(), "names": set()},
        )
        bucket["ident_ids"].add(row["account_identity_id"])
        if row.get("acct_person_id"):
            bucket["person_ids"].add(row["acct_person_id"])
        for h in (
            row.get("acct_profile_url"),
            row.get("acct_vanity_name"),
            row.get("conn_external_id"),
        ):
            norm = _normalize_handle(h)
            if norm:
                bucket["handles"].add(norm)
        if row.get("conn_external_id"):
            conn_ext_ids.setdefault(proj, set()).add(row["conn_external_id"])
            norm_url = _normalize_handle(f"https://www.linkedin.com/in/{row['conn_external_id']}")
            if norm_url:
                bucket["handles"].add(norm_url)
        for n in (row.get("acct_display_name"), row.get("acct_person_name")):
            clean_n = sanitize_display_name(n)
            if clean_n:
                bucket["names"].add(clean_n.lower())

    for proj, bucket in out.items():
        p_ids = list(bucket["person_ids"]) or [""]
        ext_ids = list(conn_ext_ids.get(proj, set())) or [""]
        ext_lower = [e.lower() for e in ext_ids]
        cur.execute(
            """
            SELECT pi.id, pi.person_id, pi.display_name, pi.vanity_name, pi.profile_url
            FROM canonical.platform_identities pi
            WHERE pi.project_id = %s
              AND (
                pi.person_id = ANY(%s)
                OR pi.username = ANY(%s)
                OR SPLIT_PART(LOWER(RTRIM(SPLIT_PART(SPLIT_PART(TRIM(pi.profile_url), '?', 1), '#', 1), '/')), '/in/', 2) = ANY(%s)
              )
            """,
            (proj, p_ids, ext_ids, ext_lower),
        )
        for srow in cur.fetchall():
            bucket["ident_ids"].add(srow["id"])
            if srow.get("person_id"):
                bucket["person_ids"].add(srow["person_id"])
            for h in (srow.get("profile_url"), srow.get("vanity_name")):
                norm = _normalize_handle(h)
                if norm:
                    bucket["handles"].add(norm)
            clean_n = sanitize_display_name(srow.get("display_name"))
            if clean_n:
                bucket["names"].add(clean_n.lower())
    return out


def fetch_audit_snapshots(
    repo: PostgresEnrichmentRepository,
    *,
    targets: list[ConversationAuditTarget] | None = None,
    project_id: Optional[str] = None,
    auto_detect_limit: int = 25,
) -> tuple[list[ConversationAuditSnapshot], list[str]]:
    """Fetch full canonical + enrichment snapshots for target conversations or heuristic suspects."""
    requested = list(targets or [])
    issue_by_id = {t.conversation_id: t.suspected_issue for t in requested}
    missing_ids: list[str] = []

    with repo._cursor() as cur:  # noqa: SLF001
        if requested:
            req_ids = [t.conversation_id for t in requested]
            cur.execute(
                """
                SELECT
                    c.id,
                    COALESCE(ca.is_spam, FALSE) AS is_spam,
                    ca.spam_confidence,
                    ca.spam_reason,
                    ca.spam_assignment_source,
                    ca.action_owner,
                    ca.action_status,
                    ca.action_summary,
                    ca.action_evidence_message_id,
                    ca.last_message_direction,
                    ca.action_assignment_source,
                    ca.action_confidence
                FROM canonical.conversations c
                LEFT JOIN enrichment.conversation_assessments ca
                  ON ca.conversation_id = c.id
                WHERE c.id = ANY(%s)
                """,
                (req_ids,),
            )
            row_map = {r["id"]: r for r in cur.fetchall()}
            rows: list[dict[str, Any]] = []
            for cid in req_ids:
                if cid in row_map:
                    rows.append(row_map[cid])
                else:
                    missing_ids.append(cid)
        else:
            filters = [
                "COALESCE(c.conversation_type, 'direct_message') = 'direct_message'",
                """(
                    (ca.action_status = 'no_action' AND ca.action_summary IS NOT NULL AND TRIM(ca.action_summary) <> '')
                    OR ca.action_status = 'scheduled'
                    OR EXISTS (
                        SELECT 1 FROM canonical.messages m
                        WHERE m.conversation_id = c.id AND m.type <> 'direct_message'
                    )
                    OR EXISTS (
                        SELECT 1 FROM canonical.external_references er
                        WHERE er.entity_type = 'Conversation'
                          AND er.entity_id = c.id
                          AND er.external_namespace <> 'linkedin:thread'
                    )
                    OR NOT EXISTS (
                        SELECT 1 FROM canonical.conversation_participants cp
                        WHERE cp.conversation_id = c.id
                    )
                )"""
            ]
            params: list[Any] = []
            if project_id:
                filters.append("c.project_id = %s")
                params.append(project_id)
            limit_sql = ""
            if auto_detect_limit > 0:
                limit_sql = "LIMIT %s"
                params.append(auto_detect_limit)
            cur.execute(
                f"""
                SELECT
                    c.id,
                    COALESCE(ca.is_spam, FALSE) AS is_spam,
                    ca.spam_confidence,
                    ca.spam_reason,
                    ca.spam_assignment_source,
                    ca.action_owner,
                    ca.action_status,
                    ca.action_summary,
                    ca.action_evidence_message_id,
                    ca.last_message_direction,
                    ca.action_assignment_source,
                    ca.action_confidence
                FROM canonical.conversations c
                LEFT JOIN enrichment.conversation_assessments ca
                  ON ca.conversation_id = c.id
                WHERE {" AND ".join(filters)}
                ORDER BY c.updated_at DESC, c.id ASC
                {limit_sql}
                """,
                params,
            )
            rows = cur.fetchall()

        if not rows:
            return [], missing_ids

        owner_sets = _load_owner_sets_by_project(cur)
        conv_ids = [r["id"] for r in rows]

        cur.execute(
            """
            SELECT entity_id AS conversation_id, external_namespace, external_id
            FROM canonical.external_references
            WHERE entity_type = 'Conversation' AND entity_id = ANY(%s)
            ORDER BY last_synced_at DESC, external_namespace ASC
            """,
            (conv_ids,),
        )
        thread_refs: dict[str, tuple[str, str]] = {}
        for tref in cur.fetchall():
            thread_refs.setdefault(
                tref["conversation_id"],
                (tref["external_namespace"], tref["external_id"]),
            )

        cur.execute(
            """
            SELECT
                ci.conversation_id,
                i.id AS intent_id,
                i.name AS intent_name,
                i.description AS intent_description,
                ci.llm_description,
                ci.evidence,
                ci.confidence,
                ci.assignment_source
            FROM enrichment.conversation_intents ci
            JOIN enrichment.intents i ON i.id = ci.intent_id
            WHERE ci.conversation_id = ANY(%s)
            ORDER BY ci.confidence DESC NULLS LAST, i.id ASC
            """,
            (conv_ids,),
        )
        intents_by_conv: dict[str, list[ConversationIntentDetail]] = {}
        for irow in cur.fetchall():
            intents_by_conv.setdefault(irow["conversation_id"], []).append(
                ConversationIntentDetail(
                    intent_id=irow["intent_id"],
                    name=irow["intent_name"],
                    description=irow.get("intent_description") or "",
                    llm_description=irow.get("llm_description"),
                    evidence=irow.get("evidence"),
                    confidence=irow.get("confidence"),
                    assignment_source=irow.get("assignment_source"),
                )
            )

        cur.execute(
            """
            SELECT ce.conversation_id, e.name AS event_name
            FROM enrichment.conversation_events ce
            JOIN enrichment.events e ON e.id = ce.event_id
            WHERE ce.conversation_id = ANY(%s)
            ORDER BY e.name ASC
            """,
            (conv_ids,),
        )
        events_by_conv: dict[str, list[str]] = {}
        for erow in cur.fetchall():
            events_by_conv.setdefault(erow["conversation_id"], []).append(erow["event_name"])

        cur.execute(
            """
            SELECT conversation_id, id, type
            FROM canonical.messages
            WHERE conversation_id = ANY(%s)
            ORDER BY created_at ASC, id ASC
            """,
            (conv_ids,),
        )
        msg_types_by_conv: dict[str, list[str]] = {}
        for mrow in cur.fetchall():
            mtype = mrow.get("type") or "direct_message"
            bucket = msg_types_by_conv.setdefault(mrow["conversation_id"], [])
            if mtype not in bucket:
                bucket.append(mtype)

        cur.execute(
            """
            SELECT DISTINCT ON (conversation_id) conversation_id, draft_text
            FROM enrichment.reply_suggestions
            WHERE conversation_id = ANY(%s)
            ORDER BY conversation_id, updated_at DESC
            """,
            (conv_ids,),
        )
        reply_by_conv = {r["conversation_id"]: r["draft_text"] for r in cur.fetchall()}

        cur.execute(
            """
            SELECT
                cp.conversation_id,
                pi.id AS identity_id,
                pi.person_id,
                p.name AS person_name,
                pi.display_name,
                pi.vanity_name,
                pi.profile_url,
                pi.identity_type
            FROM canonical.conversation_participants cp
            JOIN canonical.platform_identities pi ON pi.id = cp.platform_identity_id
            LEFT JOIN canonical.people p ON p.id = pi.person_id
            WHERE cp.conversation_id = ANY(%s)
            ORDER BY pi.display_name ASC NULLS LAST, pi.id ASC
            """,
            (conv_ids,),
        )
        parts_by_conv: dict[str, list[dict[str, Any]]] = {}
        for prow in cur.fetchall():
            parts_by_conv.setdefault(prow["conversation_id"], []).append(dict(prow))

        snapshots: list[ConversationAuditSnapshot] = []
        for r in rows:
            cid = r["id"]
            ctx = repo._load_conversation_context(cur, cid)  # noqa: SLF001
            if ctx is None:
                missing_ids.append(cid)
                continue
            owners = owner_sets.get(ctx.project_id, {})
            owner_ident_ids = frozenset(owners.get("ident_ids", set()) | set(ctx.owner_identity_ids))
            owner_person_ids = frozenset(owners.get("person_ids", set()))
            owner_handles = frozenset(owners.get("handles", set()))
            owner_names = frozenset(owners.get("names", set()))

            enriched_parts: list[dict[str, Any]] = []
            for pdict in parts_by_conv.get(cid, []):
                norm_url = _normalize_handle(pdict.get("profile_url"))
                norm_van = _normalize_handle(pdict.get("vanity_name"))
                is_owner = (
                    pdict["identity_id"] in owner_ident_ids
                    or (pdict.get("person_id") in owner_person_ids)
                    or (norm_url in owner_handles)
                    or (norm_van in owner_handles)
                )
                enriched_parts.append({**pdict, "is_owner": is_owner})

            t_ns, t_ext = thread_refs.get(cid, (None, None))
            snapshots.append(
                ConversationAuditSnapshot(
                    ctx=ctx,
                    thread_external_namespace=t_ns,
                    thread_external_id=t_ext,
                    message_types=tuple(msg_types_by_conv.get(cid, [])),
                    participants_detail=tuple(enriched_parts),
                    account_identity_ids=owner_ident_ids,
                    account_person_ids=owner_person_ids,
                    account_handles=owner_handles,
                    account_names=owner_names,
                    is_spam=bool(r["is_spam"]),
                    spam_confidence=r.get("spam_confidence"),
                    spam_reason=r.get("spam_reason"),
                    spam_assignment_source=r.get("spam_assignment_source"),
                    action_owner=r.get("action_owner"),
                    action_status=r.get("action_status"),
                    action_summary=r.get("action_summary"),
                    action_evidence_message_id=r.get("action_evidence_message_id"),
                    last_message_direction=r.get("last_message_direction"),
                    action_assignment_source=r.get("action_assignment_source"),
                    action_confidence=r.get("action_confidence"),
                    intents=tuple(intents_by_conv.get(cid, [])),
                    events=tuple(events_by_conv.get(cid, [])),
                    latest_reply_draft=reply_by_conv.get(cid),
                    suspected_issue=issue_by_id.get(cid),
                )
            )
    return snapshots, missing_ids


def detect_deterministic_findings(snap: ConversationAuditSnapshot) -> list[ConversationAuditFinding]:
    """Run factual DB-level consistency checks without calling an LLM."""
    findings: list[ConversationAuditFinding] = []
    recip_name, recip_url = _resolve_recipient_for_snapshot(snap)

    if (
        snap.action_status == "no_action"
        and snap.action_summary
        and snap.action_summary.strip()
        and any(
            kw in snap.action_summary.lower()
            for kw in ("send", "reply", "follow up", "follow-up", "reach out", "schedule", "awaiting", "share", "provide")
        )
    ):
        findings.append(
            ConversationAuditFinding(
                category="no_action_contradiction",
                severity="medium",
                verdict="confirmed_error",
                summary=(
                    f"action_status is 'no_action' (owner={snap.action_owner}) while action_summary "
                    f"contains an actionable next step: {snap.action_summary!r}."
                ),
            )
        )

    if snap.thread_external_namespace and snap.thread_external_namespace != "linkedin:thread":
        findings.append(
            ConversationAuditFinding(
                category="source_type",
                severity="medium",
                verdict="confirmed_error",
                summary=(
                    f"Source external_namespace is {snap.thread_external_namespace!r} rather than 'linkedin:thread' "
                    f"(message types={list(snap.message_types)})."
                ),
            )
        )
    elif any(mt != "direct_message" for mt in snap.message_types):
        findings.append(
            ConversationAuditFinding(
                category="source_type",
                severity="medium",
                verdict="confirmed_error",
                summary=f"Conversation contains non-DM message types: {list(snap.message_types)}.",
            )
        )

    norm_recip_url = _normalize_handle(recip_url)
    if recip_name.lower() in snap.account_names or (
        norm_recip_url and norm_recip_url in snap.account_handles
    ):
        findings.append(
            ConversationAuditFinding(
                category="participant_identity",
                severity="high",
                verdict="confirmed_error",
                summary=f"Resolved external recipient ({recip_name}, {recip_url}) matches an inbox owner account.",
            )
        )
    elif not snap.participants_detail:
        findings.append(
            ConversationAuditFinding(
                category="participant_identity",
                severity="medium",
                verdict="insufficient_evidence",
                summary="Conversation has no rows in canonical.conversation_participants.",
            )
        )

    return findings


class OpenAIConversationAuditor:
    """Uses OpenAI to audit stored enrichment analyses against original messages and report demonstrable issues."""

    def __init__(
        self,
        config: OpenAIConfig,
        *,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self.config = config
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=config.timeout_seconds)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def audit_many(
        self,
        snapshots: list[ConversationAuditSnapshot],
        *,
        allowed_intents: list[Intent],
        use_openai: bool = True,
        workers: int = 4,
        now_utc: Optional[datetime] = None,
    ) -> list[ConversationAuditReport]:
        if not snapshots:
            return []
        if not use_openai or workers <= 1 or len(snapshots) == 1:
            return [
                self.audit_one(
                    s,
                    allowed_intents=allowed_intents,
                    use_openai=use_openai,
                    now_utc=now_utc,
                )
                for s in snapshots
            ]
        with ThreadPoolExecutor(max_workers=min(workers, len(snapshots))) as pool:
            return list(
                pool.map(
                    lambda s: self.audit_one(
                        s,
                        allowed_intents=allowed_intents,
                        use_openai=use_openai,
                        now_utc=now_utc,
                    ),
                    snapshots,
                )
            )

    def audit_one(
        self,
        snap: ConversationAuditSnapshot,
        *,
        allowed_intents: list[Intent],
        use_openai: bool = True,
        now_utc: Optional[datetime] = None,
    ) -> ConversationAuditReport:
        ref_now = now_utc or datetime.now(timezone.utc)
        recip_name, recip_url = _resolve_recipient_for_snapshot(snap)
        local_findings = detect_deterministic_findings(snap)
        current_analysis = {
            "is_spam": snap.is_spam,
            "spam_reason": snap.spam_reason,
            "action_owner": snap.action_owner,
            "action_status": snap.action_status,
            "action_summary": snap.action_summary,
            "action_evidence_message_id": snap.action_evidence_message_id,
            "last_message_direction": snap.last_message_direction,
            "intents": [i.to_dict() for i in snap.intents],
            "events": list(snap.events),
            "latest_reply_draft": snap.latest_reply_draft,
        }

        if not use_openai:
            verdict = (
                "demonstrable_error"
                if any(f.verdict == "confirmed_error" for f in local_findings)
                else ("inconclusive" if local_findings else "preserved_supported")
            )
            specific = (
                "; ".join(f.summary for f in local_findings)
                if local_findings
                else "No deterministic metadata inconsistency found (offline mode; original messages not LLM-verified)."
            )
            return ConversationAuditReport(
                conversation_id=snap.ctx.conversation_id,
                project_id=snap.ctx.project_id,
                subject=snap.ctx.subject,
                source_namespace=snap.thread_external_namespace,
                thread_external_id=snap.thread_external_id,
                message_types=snap.message_types,
                recipient_name=recip_name,
                recipient_profile_url=recip_url,
                suspected_issue=snap.suspected_issue,
                verdict=verdict,
                specific_issue=specific,
                findings=tuple(local_findings),
                proposed_correction=AuditCorrectionProposal(),
                current_analysis=current_analysis,
                model_used="offline-rules",
            )

        if not self.config.enabled:
            raise RuntimeError(
                "OPENAI_API_KEY is not configured (set it in .env or environment, or pass --offline)."
            )

        return self._call_openai(
            snap=snap,
            recip_name=recip_name,
            recip_url=recip_url,
            local_findings=local_findings,
            current_analysis=current_analysis,
            allowed_intents=allowed_intents,
            now_utc=ref_now,
        )

    def _call_openai(
        self,
        *,
        snap: ConversationAuditSnapshot,
        recip_name: str,
        recip_url: Optional[str],
        local_findings: list[ConversationAuditFinding],
        current_analysis: dict[str, Any],
        allowed_intents: list[Intent],
        now_utc: datetime,
    ) -> ConversationAuditReport:
        allowed_ids = {i.id for i in allowed_intents}
        today_iso = now_utc.strftime("%Y-%m-%d")

        msg_lines: list[str] = []
        for idx, msg in enumerate(snap.ctx.messages):
            direction = (
                "OWNER"
                if (msg.author_identity_id and msg.author_identity_id in snap.account_identity_ids)
                else ("UNKNOWN" if not msg.author_identity_id else "CORRESPONDENT")
            )
            author = (
                msg.author_display_name
                or msg.author_vanity_name
                or msg.author_identity_id
                or "Unknown"
            )
            created_str = msg.created_at.isoformat() if msg.created_at else "unknown"
            rel_str = msg.relative_timestamp or ""
            msg_lines.append(
                f"[{idx}] msg_id={msg.id} direction={direction} author={author} "
                f"created_at={created_str} rel={rel_str!r}: {msg.content}"
            )
        transcript_block = "\n".join(msg_lines) if msg_lines else "(no captured messages in database)"

        part_lines = [
            f"- identity_id={p['identity_id']} is_owner={p['is_owner']} type={p.get('identity_type')} "
            f"person_id={p.get('person_id')} person_name={p.get('person_name')!r} "
            f"display_name={p.get('display_name')!r} profile_url={p.get('profile_url')!r}"
            for p in snap.participants_detail
        ]
        parts_block = "\n".join(part_lines) if part_lines else "(none in canonical.conversation_participants)"

        intents_block = "\n".join(
            f"- {d.intent_id} ({d.name}): source={d.assignment_source}, evidence={d.evidence!r}, llm_description={d.llm_description!r}"
            for d in snap.intents
        ) or "(none assigned)"

        vocab_hint_ids = sorted(
            {
                *(i.id for i in allowed_intents if any(p in i.id for p in ("business_opportunity.", "speaking_request.", "engagement_coordination.", "book_request.", "endorsement_request.", "media_request.", "advisory_request.", "consulting_request.", "other_review."))),
                *(d.intent_id for d in snap.intents),
            }
        )
        vocab_desc_by_id = {i.id: f"{i.name} — {i.description}" for i in allowed_intents}
        vocab_block = "\n".join(
            f"- {iid}: {vocab_desc_by_id.get(iid, '')}" for iid in vocab_hint_ids
        )

        system_prompt = (
            "You are a strict forensic quality auditor for a LinkedIn executive CRM.\n"
            f"Today's reference date is {today_iso}.\n"
            "Your task is to verify whether a conversation's GENERATED ANALYSIS accurately matches its ORIGINAL MESSAGES.\n\n"
            "Non-negotiable evidentiary rules:\n"
            "1. Preserve existing information whenever it is supported by the original messages.\n"
            "2. Report ONLY demonstrable errors grounded directly in the original messages and metadata.\n"
            "3. Do NOT infer missing facts or assume an outstanding action (e.g., promised follow-up, intro, or book shipment) was completed unless a message confirms completion.\n"
            "4. Check specifically for these error patterns:\n"
            "   - Reversed action ownership (`owner` vs `correspondent` vs `staff` vs `none`). Remember: OWNER is the inbox owner (Zack/Kevin); CORRESPONDENT is the other person.\n"
            "   - Reversed investment direction: `business_opportunity.investment_proposal` = counterparty offers to invest in Zack's venture; `business_opportunity.investment_invitation` = counterparty invites Zack to invest in their venture.\n"
            "   - Unfulfilled commitments (promised follow-up or book shipment) wrongly marked `completed`.\n"
            "   - Historical meetings (date before latest message date / today with no upcoming meeting planned) wrongly marked `scheduled` instead of `completed` or `no_action`.\n"
            "   - `action_status='no_action'` contradicting a non-empty actionable `action_summary` (either clarify status if an ask exists, or clear/neutralize `action_summary` if no action exists).\n"
            "   - Source type & participant identity anomalies (e.g., `linkedin:post` feed post/comment vs `linkedin:thread` DM, missing or mismatched participant).\n\n"
            "Allowed action_owner values: owner, correspondent, staff, external, none\n"
            "Allowed action_status values: awaiting_our_reply, awaiting_their_reply, scheduled, completed, no_action\n\n"
            "Relevant Intent Taxonomy subset:\n"
            f"{vocab_block}\n\n"
            "Return ONLY valid JSON matching this schema:\n"
            "{\n"
            '  "verdict": "demonstrable_error|preserved_supported|inconclusive",\n'
            '  "specific_issue": "<1-2 crisp sentences stating the exact finding verified against the messages>",\n'
            '  "findings": [\n'
            "    {\n"
            '      "category": "action_ownership|action_completion|chronology|intent_direction|no_action_contradiction|participant_identity|source_type|spam_classification|event_normalization|other",\n'
            '      "severity": "high|medium|low|none",\n'
            '      "verdict": "confirmed_error|supported_as_is|insufficient_evidence",\n'
            '      "summary": "<exact comparison between stored field and original message>",\n'
            '      "evidence_message_indices": [0],\n'
            '      "evidence_quotes": ["<short verbatim quote>"]\n'
            "    }\n"
            "  ],\n"
            '  "proposed_correction": {\n'
            '    "action_owner": "<owner|correspondent|staff|external|none or null if unchanged>",\n'
            '    "action_status": "<awaiting_our_reply|awaiting_their_reply|scheduled|completed|no_action or null if unchanged>",\n'
            '    "action_summary": "<corrected summary or null>",\n'
            '    "clear_action_summary": false,\n'
            '    "evidence_message_index": 0,\n'
            '    "add_intent_ids": [],\n'
            '    "remove_intent_ids": [],\n'
            '    "is_spam": null,\n'
            '    "rationale": "<why these exact fields should change, or null if preserved>"\n'
            "  }\n"
            "}"
        )

        local_hint = (
            "\nDeterministic Pre-Checks:\n" + "\n".join(f"- {f.summary}" for f in local_findings)
            if local_findings
            else ""
        )
        user_prompt = (
            f"Conversation ID: {snap.ctx.conversation_id}\n"
            f"Project: {snap.ctx.project_id}\n"
            f"Source Ref: namespace={snap.thread_external_namespace}, external_id={snap.thread_external_id}, message_types={list(snap.message_types)}\n"
            f"Subject: {snap.ctx.subject}\n"
            f"Resolved Recipient: {recip_name} ({recip_url or 'N/A'})\n"
            f"Suspected Issue Reported: {snap.suspected_issue or 'None specified (general audit)'}\n\n"
            f"Participants in DB:\n{parts_block}\n\n"
            f"Current Stored Enrichment:\n"
            f"- is_spam: {snap.is_spam} (confidence={snap.spam_confidence}, reason={snap.spam_reason!r}, source={snap.spam_assignment_source})\n"
            f"- action_owner: {snap.action_owner} | action_status: {snap.action_status} | last_message_direction: {snap.last_message_direction} | action_source: {snap.action_assignment_source}\n"
            f"- action_summary: {snap.action_summary!r}\n"
            f"- action_evidence_message_id: {snap.action_evidence_message_id}\n"
            f"- intents:\n{intents_block}\n"
            f"- events: {list(snap.events)}\n"
            f"- latest_reply_draft: {snap.latest_reply_draft!r}\n"
            f"{local_hint}\n\n"
            f"Original Messages (chronological):\n{transcript_block}"
        )

        body = {
            "model": self.config.model,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        payload = post_openai_chat_completion(
            self._client,
            self.config,
            body,
            context_label=f"audit:{snap.ctx.conversation_id}",
        )
        raw_content = (payload.get("choices") or [{}])[0].get("message", {}).get("content", "")
        if not raw_content:
            raise ValueError("OpenAI audit response contained empty content")
        parsed = json.loads(_strip_json_fences(raw_content))

        verdict = str(parsed.get("verdict") or "inconclusive").strip().lower()
        if verdict not in ("demonstrable_error", "preserved_supported", "inconclusive"):
            verdict = "inconclusive"
        specific_issue = (
            " ".join(str(parsed.get("specific_issue") or "").split()).strip()
            or "No issue explanation returned."
        )

        findings: list[ConversationAuditFinding] = []
        for fobj in parsed.get("findings") or []:
            if not isinstance(fobj, dict):
                continue
            indices = fobj.get("evidence_message_indices") or []
            ev_msg_ids = tuple(
                snap.ctx.messages[idx].id
                for idx in indices
                if isinstance(idx, int) and 0 <= idx < len(snap.ctx.messages)
            )
            quotes = tuple(
                str(q).strip()
                for q in (fobj.get("evidence_quotes") or [])
                if str(q).strip()
            )
            f_verdict = str(fobj.get("verdict") or "supported_as_is").strip().lower()
            if f_verdict not in ("confirmed_error", "supported_as_is", "insufficient_evidence"):
                f_verdict = "insufficient_evidence"
            findings.append(
                ConversationAuditFinding(
                    category=str(fobj.get("category") or "other").strip(),
                    severity=str(fobj.get("severity") or "none").strip().lower(),
                    verdict=f_verdict,
                    summary=str(fobj.get("summary") or "").strip(),
                    evidence_message_ids=ev_msg_ids,
                    evidence_quotes=quotes,
                )
            )

        corr_raw = parsed.get("proposed_correction") if isinstance(parsed.get("proposed_correction"), dict) else {}
        prop_owner = corr_raw.get("action_owner")
        if prop_owner is not None:
            prop_owner = str(prop_owner).strip().lower()
            if prop_owner not in VALID_ACTION_OWNERS:
                prop_owner = None
        prop_status = corr_raw.get("action_status")
        if prop_status is not None:
            prop_status = str(prop_status).strip().lower()
            if prop_status not in VALID_ACTION_STATUSES:
                prop_status = None

        prop_summary = corr_raw.get("action_summary")
        if prop_summary is not None:
            prop_summary = str(prop_summary).strip() or None
        clear_summary = bool(corr_raw.get("clear_action_summary", False)) and bool(
            snap.action_summary
        )

        ev_idx = corr_raw.get("evidence_message_index")
        ev_msg_id = (
            snap.ctx.messages[ev_idx].id
            if isinstance(ev_idx, int) and 0 <= ev_idx < len(snap.ctx.messages)
            else None
        )
        add_intents = tuple(
            str(iid).strip()
            for iid in (corr_raw.get("add_intent_ids") or [])
            if str(iid).strip() in allowed_ids
        )
        remove_intents = tuple(
            str(iid).strip()
            for iid in (corr_raw.get("remove_intent_ids") or [])
            if str(iid).strip()
        )
        prop_spam = corr_raw.get("is_spam")
        if prop_spam is not None and not isinstance(prop_spam, bool):
            prop_spam = None

        proposal = AuditCorrectionProposal(
            action_owner=prop_owner if prop_owner != snap.action_owner else None,
            action_status=prop_status if prop_status != snap.action_status else None,
            action_summary=prop_summary,
            clear_action_summary=clear_summary,
            action_evidence_message_id=ev_msg_id,
            add_intent_ids=add_intents,
            remove_intent_ids=remove_intents,
            is_spam=prop_spam if (prop_spam is not None and prop_spam != snap.is_spam) else None,
            rationale=(str(corr_raw.get("rationale") or "").strip() or None),
        )

        return ConversationAuditReport(
            conversation_id=snap.ctx.conversation_id,
            project_id=snap.ctx.project_id,
            subject=snap.ctx.subject,
            source_namespace=snap.thread_external_namespace,
            thread_external_id=snap.thread_external_id,
            message_types=snap.message_types,
            recipient_name=recip_name,
            recipient_profile_url=recip_url,
            suspected_issue=snap.suspected_issue,
            verdict=verdict,
            specific_issue=specific_issue,
            findings=tuple(findings),
            proposed_correction=proposal,
            current_analysis=current_analysis,
            model_used=self.config.model,
        )


def apply_audit_correction(
    repo: PostgresEnrichmentRepository,
    snap: ConversationAuditSnapshot,
    report: ConversationAuditReport,
    *,
    source: AssignmentSource = AssignmentSource.HUMAN,
) -> bool:
    """Apply validated corrections from an audit report to PostgreSQL, preserving verified fields."""
    prop = report.proposed_correction
    if report.verdict != "demonstrable_error" or not prop.has_changes:
        return False

    changed = False
    version = f"openai-audit:{report.model_used or 'manual'}"
    ev_text = prop.rationale or report.specific_issue

    if (
        prop.action_owner is not None
        or prop.action_status is not None
        or prop.action_summary is not None
        or prop.clear_action_summary
    ):
        new_owner = prop.action_owner or snap.action_owner or "none"
        new_status = prop.action_status or snap.action_status or "no_action"
        new_summary = None if prop.clear_action_summary else (prop.action_summary if prop.action_summary is not None else snap.action_summary)
        repo.record_action_assessment(
            conversation_id=snap.ctx.conversation_id,
            project_id=snap.ctx.project_id,
            input_revision=snap.ctx.revision,
            action=ActionAssessmentResult(
                action_owner=new_owner,
                action_status=new_status,
                action_summary=new_summary,
                action_evidence_message_id=prop.action_evidence_message_id or snap.action_evidence_message_id,
                last_message_direction=snap.last_message_direction or "unknown",
                confidence=0.95,
            ),
            source=source,
            model_or_rule_version=version,
        )
        changed = True

    if prop.is_spam is not None:
        repo.record_spam_assessment(
            conversation_id=snap.ctx.conversation_id,
            project_id=snap.ctx.project_id,
            input_revision=snap.ctx.revision,
            assessment=SpamAssessmentResult(
                is_spam=prop.is_spam,
                confidence=0.95,
                reason=ev_text,
            ),
            source=source,
            model_or_rule_version=version,
        )
        changed = True

    if prop.add_intent_ids or prop.remove_intent_ids:
        existing_ids = [d.intent_id for d in snap.intents]
        keep_ids = [iid for iid in existing_ids if iid not in set(prop.remove_intent_ids)]
        for add_id in prop.add_intent_ids:
            if add_id not in keep_ids:
                repo.assign_intent(
                    conversation_id=snap.ctx.conversation_id,
                    intent_id=add_id,
                    source=source,
                    input_revision=snap.ctx.revision,
                    project_id=snap.ctx.project_id,
                    confidence=0.95,
                    evidence=ev_text,
                    model_or_rule_version=version,
                )
                keep_ids.append(add_id)
                changed = True
        if prop.remove_intent_ids:
            with repo._cursor() as cur:  # noqa: SLF001
                cur.execute(
                    """
                    DELETE FROM enrichment.conversation_intents
                    WHERE conversation_id = %s AND intent_id = ANY(%s)
                    """,
                    (snap.ctx.conversation_id, list(prop.remove_intent_ids)),
                )
                if cur.rowcount:
                    changed = True

    return changed
