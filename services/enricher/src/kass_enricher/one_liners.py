from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import re
from typing import Any, Optional

import httpx

from kass_contracts import (
    best_person_display_name,
    normalize_linkedin_profile_url,
    parse_relative_timestamp,
    sanitize_display_name,
)
from kass_enricher.models import ConversationContext, ConversationParticipantRecord
from kass_enricher.openai_client import (
    OpenAIConfig,
    _strip_json_fences,
    post_openai_chat_completion,
)
from kass_enricher.postgres_repository import PostgresEnrichmentRepository


_FILLER_PREFIX_RE = re.compile(
    r"^(?:this\s+conversation\s+(?:is\s+about|focuses\s+on)|"
    r"conversation\s+(?:initiated|started)\s+(?:with|by)\s+[^:,\-]+[,\-:\s]*|"
    r"the\s+conversation\s+(?:covers|discusses|is\s+regarding)|"
    r"in\s+this\s+conversation,?\s*)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ConversationIntentDetail:
    intent_id: str
    name: str
    description: str = ""
    llm_description: Optional[str] = None
    evidence: Optional[str] = None
    confidence: Optional[float] = None
    assignment_source: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent_id": self.intent_id,
            "name": self.name,
            "description": self.description,
            "llm_description": self.llm_description,
            "evidence": self.evidence,
            "confidence": self.confidence,
            "assignment_source": self.assignment_source,
        }


@dataclass(frozen=True)
class ConversationOneLinerRecord:
    conversation_id: str
    project_id: str
    subject: Optional[str]
    recipient_name: str
    recipient_linkedin_url: Optional[str]
    intent_ids: tuple[str, ...]
    intent_names: tuple[str, ...]
    event_names: tuple[str, ...]
    is_spam: bool
    initial_contact_date: str
    latest_message_date: str
    days_since_latest: int
    last_message_from: str
    message_count: int
    context_label: str
    stale_with_open_agenda: bool
    open_agenda_note: str
    summary: str
    one_liner: str
    intents: tuple[ConversationIntentDetail, ...] = ()
    intent_descriptions: tuple[str, ...] = ()
    intent_llm_descriptions: tuple[str, ...] = ()
    thread_external_id: Optional[str] = None
    thread_external_namespace: Optional[str] = None
    recipient_person_id: Optional[str] = None
    recipient_identity_id: Optional[str] = None
    initial_message_id: Optional[str] = None
    latest_message_id: Optional[str] = None
    intent_evidence: tuple[str, ...] = ()
    action_owner: str = "none"
    action_status: str = "no_action"
    action_summary: Optional[str] = None
    action_evidence_message_id: Optional[str] = None
    last_message_direction: str = "unknown"

    def to_dict(self) -> dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "project_id": self.project_id,
            "thread_external_id": self.thread_external_id,
            "thread_external_namespace": self.thread_external_namespace,
            "subject": self.subject,
            "recipient_name": self.recipient_name,
            "recipient_linkedin_url": self.recipient_linkedin_url,
            "recipient_person_id": self.recipient_person_id,
            "recipient_identity_id": self.recipient_identity_id,
            "intent_ids": list(self.intent_ids),
            "intent_names": list(self.intent_names),
            "intent_descriptions": list(self.intent_descriptions),
            "intent_llm_descriptions": list(self.intent_llm_descriptions),
            "intent_evidence": list(self.intent_evidence),
            "intents": [i.to_dict() for i in self.intents],
            "event_names": list(self.event_names),
            "is_spam": self.is_spam,
            "initial_contact_date": self.initial_contact_date,
            "initial_message_id": self.initial_message_id,
            "latest_message_date": self.latest_message_date,
            "latest_message_id": self.latest_message_id,
            "days_since_latest": self.days_since_latest,
            "last_message_from": self.last_message_from,
            "last_message_direction": self.last_message_direction,
            "message_count": self.message_count,
            "context_label": self.context_label,
            "action_owner": self.action_owner,
            "action_status": self.action_status,
            "action_summary": self.action_summary,
            "action_evidence_message_id": self.action_evidence_message_id,
            "stale_with_open_agenda": self.stale_with_open_agenda,
            "open_agenda_note": self.open_agenda_note,
            "summary": self.summary,
            "one_liner": self.one_liner,
        }


@dataclass
class ConversationOneLinerInput:
    ctx: ConversationContext
    account_identity_ids: set[str] = field(default_factory=set)
    account_person_ids: set[str] = field(default_factory=set)
    account_handles: set[str] = field(default_factory=set)
    account_names: set[str] = field(default_factory=set)
    thread_external_id: Optional[str] = None
    thread_external_namespace: Optional[str] = None
    intent_ids: tuple[str, ...] = ()
    intent_names: tuple[str, ...] = ()
    intents: tuple[ConversationIntentDetail, ...] = ()
    event_names: tuple[str, ...] = ()
    is_spam: bool = False
    spam_reason: Optional[str] = None
    action_owner: Optional[str] = None
    action_status: Optional[str] = None
    action_summary: Optional[str] = None
    action_evidence_message_id: Optional[str] = None
    last_message_direction: Optional[str] = None
    action_assignment_source: Optional[str] = None
    action_confidence: Optional[float] = None


def _normalize_handle(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    norm = normalize_linkedin_profile_url(value)
    if norm and ("://" in norm or "/" in value):
        return norm.lower().rstrip("/")
    cleaned = value.strip().lower().rstrip("/")
    return cleaned or None


def _is_owner_participant(
    participant: ConversationParticipantRecord, item: ConversationOneLinerInput
) -> bool:
    if participant.identity_id in item.account_identity_ids:
        return True
    if participant.person_id and participant.person_id in item.account_person_ids:
        return True
    norm_url = _normalize_handle(participant.profile_url)
    if norm_url and norm_url in item.account_handles:
        return True
    norm_vanity = _normalize_handle(participant.vanity_name)
    if norm_vanity and norm_vanity in item.account_handles:
        return True
    return False


def _build_linkedin_url(participant: ConversationParticipantRecord) -> Optional[str]:
    clean = normalize_linkedin_profile_url(participant.profile_url)
    if clean:
        return clean
    if participant.vanity_name:
        return normalize_linkedin_profile_url(
            f"https://www.linkedin.com/in/{participant.vanity_name.strip()}"
        )
    return None


def _resolve_recipient_record(
    item: ConversationOneLinerInput,
) -> tuple[str, Optional[str], Optional[str], Optional[str]]:
    """Select (recipient_name, recipient_url, recipient_identity_id, recipient_person_id)."""
    candidates = [
        p
        for p in item.ctx.participants
        if not _is_owner_participant(p, item) and p.identity_type == "person"
    ]
    if not candidates:
        candidates = [
            p
            for p in item.ctx.participants
            if not _is_owner_participant(p, item)
        ]

    clean_subject = sanitize_display_name(item.ctx.subject)
    if candidates:
        chosen = candidates[0]
        if clean_subject:
            subj_lower = clean_subject.lower()
            for cand in candidates:
                c_name = sanitize_display_name(cand.display_name)
                if c_name and c_name.lower() == subj_lower:
                    chosen = cand
                    break

        name = best_person_display_name(
            display_name=chosen.display_name,
            vanity_name=chosen.vanity_name,
            profile_url=chosen.profile_url,
            fallback_id=clean_subject or chosen.identity_id,
        )
        return name, _build_linkedin_url(chosen), chosen.identity_id, chosen.person_id

    # Fallback: scan message authors for a non-owner sender before falling back to subject
    for msg in item.ctx.messages:
        if msg.author_identity_id and msg.author_identity_id in item.account_identity_ids:
            continue
        norm_url = _normalize_handle(msg.author_profile_url)
        norm_vanity = _normalize_handle(msg.author_vanity_name)
        if (norm_url and norm_url in item.account_handles) or (
            norm_vanity and norm_vanity in item.account_handles
        ):
            continue
        author_name = sanitize_display_name(msg.author_display_name)
        if author_name and author_name.lower() in item.account_names:
            continue
        if author_name or norm_url or norm_vanity:
            url = normalize_linkedin_profile_url(msg.author_profile_url) or (
                normalize_linkedin_profile_url(f"https://www.linkedin.com/in/{msg.author_vanity_name.strip()}")
                if msg.author_vanity_name
                else None
            )
            name = best_person_display_name(
                display_name=msg.author_display_name,
                vanity_name=msg.author_vanity_name,
                profile_url=msg.author_profile_url,
                fallback_id=clean_subject or msg.author_identity_id or "Unknown Recipient",
            )
            return name, url, msg.author_identity_id, None

    if clean_subject and clean_subject.lower() not in item.account_names:
        return clean_subject, None, None, None
    return "Unknown Recipient", None, None, None


def resolve_recipient(item: ConversationOneLinerInput) -> tuple[str, Optional[str]]:
    """Select the primary external recipient name and LinkedIn profile URL."""
    name, url, _, _ = _resolve_recipient_record(item)
    return name, url


def extract_message_dates_with_provenance(
    ctx: ConversationContext, *, now_utc: Optional[datetime] = None
) -> tuple[str, str, int, Optional[str], Optional[str]]:
    """Return (initial_contact_date, latest_message_date, days_since_latest, initial_message_id, latest_message_id)."""
    ref_now = now_utc or datetime.now(timezone.utc)
    resolved_entries: list[tuple[datetime, str]] = []

    for msg in ctx.messages:
        msg_dt = msg.created_at
        if msg_dt is not None and msg_dt.tzinfo is None:
            msg_dt = msg_dt.replace(tzinfo=timezone.utc)

        anchor = msg_dt or ctx.updated_at
        if anchor.tzinfo is None:
            anchor = anchor.replace(tzinfo=timezone.utc)

        parsed_rel = parse_relative_timestamp(msg.relative_timestamp, reference_dt=anchor)
        if parsed_rel is not None:
            # Prefer historical date parsed from LinkedIn text over fallback ingest timestamp
            if msg_dt is None or parsed_rel.date() < msg_dt.date():
                msg_dt = parsed_rel

        if msg_dt is not None:
            resolved_entries.append((msg_dt, msg.id))

    if resolved_entries:
        first_dt, first_msg_id = min(resolved_entries, key=lambda pair: (pair[0], pair[1]))
        last_dt, last_msg_id = max(resolved_entries, key=lambda pair: (pair[0], pair[1]))
    else:
        first_dt = ctx.updated_at
        last_dt = ctx.updated_at
        first_msg_id = None
        last_msg_id = None
        if first_dt.tzinfo is None:
            first_dt = first_dt.replace(tzinfo=timezone.utc)
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)

    days_since = max(0, (ref_now.date() - last_dt.date()).days)
    return (
        first_dt.strftime("%Y-%m-%d"),
        last_dt.strftime("%Y-%m-%d"),
        days_since,
        first_msg_id,
        last_msg_id,
    )


def extract_message_dates(
    ctx: ConversationContext, *, now_utc: Optional[datetime] = None
) -> tuple[str, str, int]:
    """Return (initial_contact_date, latest_message_date, days_since_latest), recovering dates from relative_timestamp."""
    initial_date, latest_date, days_since, _, _ = extract_message_dates_with_provenance(
        ctx, now_utc=now_utc
    )
    return initial_date, latest_date, days_since


def determine_last_message_from(
    item: ConversationOneLinerInput, recipient_identity_id: Optional[str]
) -> str:
    if not item.ctx.messages:
        return "Unknown"
    last_msg = item.ctx.messages[-1]
    author_id = last_msg.author_identity_id
    if author_id and author_id in item.account_identity_ids:
        return "Owner (outbound)"
    norm_url = _normalize_handle(last_msg.author_profile_url)
    norm_vanity = _normalize_handle(last_msg.author_vanity_name)
    if (norm_url and norm_url in item.account_handles) or (
        norm_vanity and norm_vanity in item.account_handles
    ):
        return "Owner (outbound)"
    if recipient_identity_id and author_id == recipient_identity_id:
        return "Recipient (inbound)"
    if last_msg.author_display_name:
        return last_msg.author_display_name
    return "Unknown"


def clean_summary_text(raw: str) -> str:
    text = " ".join(raw.split()).strip()
    cleaned = _FILLER_PREFIX_RE.sub("", text).strip()
    if cleaned:
        return cleaned[0].upper() + cleaned[1:]
    return text


def resolve_intent_details(item: ConversationOneLinerInput) -> tuple[ConversationIntentDetail, ...]:
    if item.intents:
        return item.intents
    details: list[ConversationIntentDetail] = []
    max_len = max(len(item.intent_ids), len(item.intent_names))
    for idx in range(max_len):
        iid = item.intent_ids[idx] if idx < len(item.intent_ids) else ""
        iname = item.intent_names[idx] if idx < len(item.intent_names) else iid
        if iid or iname:
            details.append(ConversationIntentDetail(intent_id=iid or iname, name=iname or iid))
    return tuple(details)


def format_context_label(item: ConversationOneLinerInput) -> str:
    parts: list[str] = []
    details = resolve_intent_details(item)
    if details:
        formatted_intents: list[str] = []
        for d in details:
            clean_desc = " ".join((d.description or "").split()).strip()
            clean_llm = " ".join((d.llm_description or "").split()).strip()
            header = f"{d.name} [{d.intent_id}]" if d.intent_id and d.name != d.intent_id else (d.name or d.intent_id)
            desc_parts: list[str] = []
            if clean_desc:
                desc_parts.append(clean_desc)
            if clean_llm:
                desc_parts.append(f"LLM: {clean_llm}")
            if desc_parts:
                formatted_intents.append(f"{header}: {'; '.join(desc_parts)}")
            else:
                formatted_intents.append(header)
        parts.append(" + ".join(formatted_intents))
    else:
        parts.append("Unclassified")

    if item.event_names:
        parts.append(f"Events: {', '.join(item.event_names)}")
    if item.is_spam:
        parts.append("SPAM")
    return " | ".join(parts)


def format_one_liner_string(
    *,
    project_id: str,
    recipient_name: str,
    recipient_url: Optional[str],
    context_label: str,
    initial_date: str,
    latest_date: str,
    stale_with_open_agenda: bool,
    open_agenda_note: str,
    summary: str,
    conversation_id: Optional[str] = None,
    thread_external_id: Optional[str] = None,
    initial_message_id: Optional[str] = None,
    latest_message_id: Optional[str] = None,
) -> str:
    url_part = recipient_url or "N/A"
    stale_flag = "Yes" if stale_with_open_agenda else "No"
    clean_note = " ".join(open_agenda_note.split()).strip()
    clean_summary = clean_summary_text(summary)
    stale_text = f"{stale_flag} ({clean_note})" if clean_note else stale_flag
    ref_parts: list[str] = []
    if conversation_id:
        ref_parts.append(f"conv={conversation_id}")
    if thread_external_id:
        ref_parts.append(f"thread={thread_external_id}")
    if initial_message_id or latest_message_id:
        ref_parts.append(f"msgs={initial_message_id or '?'}..{latest_message_id or '?'}")
    ref_segment = f" | Ref: {' '.join(ref_parts)}" if ref_parts else ""
    return (
        f"[{project_id}] {recipient_name} ({url_part}) | "
        f"Context: {context_label} | "
        f"Initial: {initial_date} | Latest: {latest_date} | "
        f"Stale Open Agenda: {stale_text} | {clean_summary}{ref_segment}"
    )


def fetch_conversations_for_one_liners(
    repo: PostgresEnrichmentRepository,
    *,
    project_id: Optional[str] = None,
    conversation_id: Optional[str] = None,
    exclude_spam: bool = False,
    limit: Optional[int] = 0,
) -> list[ConversationOneLinerInput]:
    """Load canonical conversations + schema enrichment context from PostgreSQL."""
    filters = ["COALESCE(c.conversation_type, 'direct_message') = 'direct_message'"]
    params: list[Any] = []
    if project_id:
        filters.append("c.project_id = %s")
        params.append(project_id)
    if conversation_id:
        filters.append("c.id = %s")
        params.append(conversation_id)
    if exclude_spam:
        filters.append("COALESCE(ca.is_spam, FALSE) = FALSE")

    where_sql = " AND ".join(filters)
    limit_sql = ""
    if limit is not None and limit > 0:
        limit_sql = "LIMIT %s"
        params.append(limit)

    items: list[ConversationOneLinerInput] = []
    with repo._cursor() as cur:  # noqa: SLF001
        cur.execute(
            f"""
            SELECT
                c.id,
                COALESCE(ca.is_spam, FALSE) AS is_spam,
                ca.spam_reason,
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
            LEFT JOIN (
                SELECT conversation_id, MAX(created_at) AS max_msg_created_at
                FROM canonical.messages
                GROUP BY conversation_id
            ) msg_agg ON msg_agg.conversation_id = c.id
            WHERE {where_sql}
            ORDER BY COALESCE(msg_agg.max_msg_created_at, c.updated_at) DESC, c.id ASC
            {limit_sql}
            """,
            params,
        )
        rows = cur.fetchall()
        if not rows:
            return []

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
            LEFT JOIN canonical.platform_identities pi
              ON pi.id = pc.account_identity_id
            LEFT JOIN canonical.people p
              ON p.id = pi.person_id
            LEFT JOIN canonical.external_references er
              ON er.project_id = pc.project_id
             AND er.platform_id = pc.platform_id
             AND er.entity_type = 'PlatformConnection'
             AND er.entity_id = pc.id
            """
        )
        acct_by_project: dict[str, set[str]] = {}
        acct_people_by_project: dict[str, set[str]] = {}
        acct_handles_by_project: dict[str, set[str]] = {}
        acct_names_by_project: dict[str, set[str]] = {}
        conn_ext_ids_by_project: dict[str, set[str]] = {}
        for conn_row in cur.fetchall():
            proj = conn_row["project_id"]
            acct_by_project.setdefault(proj, set()).add(conn_row["account_identity_id"])
            if conn_row.get("acct_person_id"):
                acct_people_by_project.setdefault(proj, set()).add(conn_row["acct_person_id"])
            for raw_handle in (
                conn_row.get("acct_profile_url"),
                conn_row.get("acct_vanity_name"),
                conn_row.get("conn_external_id"),
            ):
                norm = _normalize_handle(raw_handle)
                if norm:
                    acct_handles_by_project.setdefault(proj, set()).add(norm)
            if conn_row.get("conn_external_id"):
                conn_ext_ids_by_project.setdefault(proj, set()).add(conn_row["conn_external_id"])
                norm_conn_url = _normalize_handle(
                    f"https://www.linkedin.com/in/{conn_row['conn_external_id']}"
                )
                if norm_conn_url:
                    acct_handles_by_project.setdefault(proj, set()).add(norm_conn_url)
            for raw_name in (conn_row.get("acct_display_name"), conn_row.get("acct_person_name")):
                clean_n = sanitize_display_name(raw_name)
                if clean_n:
                    acct_names_by_project.setdefault(proj, set()).add(clean_n.lower())

        # Expand owner identity sets with any secondary platform_identities sharing owner person_id or conn_external_id
        for proj in list(acct_by_project.keys()):
            p_ids = list(acct_people_by_project.get(proj, set()))
            ext_ids = list(conn_ext_ids_by_project.get(proj, set()))
            ext_ids_lower = [e.lower() for e in ext_ids]
            if not p_ids and not ext_ids:
                continue
            cur.execute(
                """
                SELECT pi.id, pi.person_id, pi.display_name, pi.vanity_name, pi.profile_url
                FROM canonical.platform_identities pi
                WHERE pi.project_id = %s
                  AND (
                    pi.person_id = ANY(%s)
                    OR pi.username = ANY(%s)
                    OR SPLIT_PART(LOWER(RTRIM(SPLIT_PART(SPLIT_PART(TRIM(pi.profile_url), '?', 1), '#', 1), '/')), '/in/', 2) = ANY(%s)
                    OR EXISTS (
                        SELECT 1
                        FROM canonical.external_references er2
                        WHERE er2.project_id = pi.project_id
                          AND er2.platform_id = pi.platform_id
                          AND er2.entity_type = 'PlatformIdentity'
                          AND er2.entity_id = pi.id
                          AND er2.external_id = ANY(%s)
                    )
                  )
                """,
                (proj, p_ids or [""], ext_ids or [""], ext_ids_lower or [""], ext_ids or [""]),
            )
            for srow in cur.fetchall():
                acct_by_project.setdefault(proj, set()).add(srow["id"])
                if srow.get("person_id"):
                    acct_people_by_project.setdefault(proj, set()).add(srow["person_id"])
                for raw_handle in (srow.get("profile_url"), srow.get("vanity_name")):
                    norm = _normalize_handle(raw_handle)
                    if norm:
                        acct_handles_by_project.setdefault(proj, set()).add(norm)
                clean_n = sanitize_display_name(srow.get("display_name"))
                if clean_n:
                    acct_names_by_project.setdefault(proj, set()).add(clean_n.lower())

        conv_ids = [r["id"] for r in rows]

        cur.execute(
            """
            SELECT entity_id AS conversation_id, external_namespace, external_id
            FROM canonical.external_references
            WHERE entity_type = 'Conversation'
              AND entity_id = ANY(%s)
            ORDER BY last_synced_at DESC, external_namespace ASC
            """,
            (conv_ids,),
        )
        thread_ref_by_conv: dict[str, tuple[str, str]] = {}
        for tref in cur.fetchall():
            cid_ref = tref["conversation_id"]
            if cid_ref not in thread_ref_by_conv:
                thread_ref_by_conv[cid_ref] = (
                    tref["external_namespace"],
                    tref["external_id"],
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
            events_by_conv.setdefault(erow["conversation_id"], []).append(
                erow["event_name"]
            )

        for r in rows:
            cid = r["id"]
            ctx = repo._load_conversation_context(cur, cid)  # noqa: SLF001
            if ctx is None:
                continue
            conv_intents = tuple(intents_by_conv.get(cid, []))
            thread_ns, thread_ext_id = thread_ref_by_conv.get(cid, (None, None))
            items.append(
                ConversationOneLinerInput(
                    ctx=ctx,
                    account_identity_ids=acct_by_project.get(ctx.project_id, set()),
                    account_person_ids=acct_people_by_project.get(ctx.project_id, set()),
                    account_handles=acct_handles_by_project.get(ctx.project_id, set()),
                    account_names=acct_names_by_project.get(ctx.project_id, set()),
                    thread_external_id=thread_ext_id,
                    thread_external_namespace=thread_ns,
                    intent_ids=tuple(d.intent_id for d in conv_intents),
                    intent_names=tuple(d.name for d in conv_intents),
                    intents=conv_intents,
                    event_names=tuple(events_by_conv.get(cid, [])),
                    is_spam=bool(r["is_spam"]),
                    spam_reason=r["spam_reason"],
                    action_owner=r.get("action_owner"),
                    action_status=r.get("action_status"),
                    action_summary=r.get("action_summary"),
                    action_evidence_message_id=r.get("action_evidence_message_id"),
                    last_message_direction=r.get("last_message_direction"),
                    action_assignment_source=r.get("action_assignment_source"),
                    action_confidence=r.get("action_confidence"),
                )
            )
    return items


class OpenAIOneLinerGenerator:
    """Generates report-grade one-line conversation summaries from PostgreSQL state and OpenAI."""

    def __init__(
        self,
        config: OpenAIConfig,
        *,
        client: Optional[httpx.Client] = None,
        stale_days: int = 14,
    ) -> None:
        self.config = config
        self.stale_days = stale_days
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=config.timeout_seconds)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def generate_many(
        self,
        items: list[ConversationOneLinerInput],
        *,
        use_openai: bool = True,
        workers: int = 8,
        now_utc: Optional[datetime] = None,
    ) -> list[ConversationOneLinerRecord]:
        if not items:
            return []
        if not use_openai or workers <= 1 or len(items) == 1:
            return [
                self.generate_one_liner(item, use_openai=use_openai, now_utc=now_utc)
                for item in items
            ]
        with ThreadPoolExecutor(max_workers=min(workers, len(items))) as pool:
            return list(
                pool.map(
                    lambda it: self.generate_one_liner(
                        it, use_openai=use_openai, now_utc=now_utc
                    ),
                    items,
                )
            )

    def generate_one_liner(
        self,
        item: ConversationOneLinerInput,
        *,
        use_openai: bool = True,
        now_utc: Optional[datetime] = None,
    ) -> ConversationOneLinerRecord:
        ref_now = now_utc or datetime.now(timezone.utc)
        recipient_name, recipient_url, recipient_id, recipient_person_id = _resolve_recipient_record(item)
        initial_date, latest_date, days_since, initial_msg_id, latest_msg_id = extract_message_dates_with_provenance(
            item.ctx, now_utc=ref_now
        )
        last_from = determine_last_message_from(item, recipient_id)
        context_label = format_context_label(item)

        if use_openai:
            if not self.config.enabled:
                raise RuntimeError(
                    "OPENAI_API_KEY is not configured (set it in .env or environment, or pass --offline)."
                )
            summary, stale_open, open_note = self._call_openai(
                item=item,
                recipient_name=recipient_name,
                recipient_url=recipient_url,
                context_label=context_label,
                initial_date=initial_date,
                latest_date=latest_date,
                days_since=days_since,
                last_from=last_from,
                today_iso=ref_now.strftime("%Y-%m-%d"),
            )
        else:
            summary, stale_open, open_note = self._fallback_summary(
                item=item, days_since=days_since, last_from=last_from
            )

        summary = clean_summary_text(summary)
        has_persisted_action = (
            item.last_message_direction is not None
            or item.action_summary is not None
            or item.action_assignment_source in ("ai", "human")
            or item.action_confidence is not None
        )
        if has_persisted_action:
            action_owner = item.action_owner or "none"
            action_status = item.action_status or "no_action"
            action_summary = item.action_summary or open_note
            last_dir = item.last_message_direction or (
                "outbound"
                if last_from.startswith("Owner")
                else ("inbound" if last_from.startswith("Recipient") else "unknown")
            )
            stale_open = (
                action_owner in ("owner", "staff")
                and action_status == "awaiting_our_reply"
                and days_since >= self.stale_days
            )
            open_note = (
                f"{action_owner}:{action_status}"
                if not item.action_summary
                else f"{action_owner}:{action_status} - {item.action_summary}"
            )
        else:
            action_owner = "none" if item.is_spam else ("owner" if stale_open else "none")
            action_status = (
                "no_action"
                if item.is_spam
                else ("awaiting_our_reply" if stale_open else "no_action")
            )
            action_summary = open_note
            last_dir = (
                "outbound"
                if last_from.startswith("Owner")
                else ("inbound" if last_from.startswith("Recipient") else "unknown")
            )
        details = resolve_intent_details(item)
        intent_ids = tuple(d.intent_id for d in details) or item.intent_ids
        intent_names = tuple(d.name for d in details) or item.intent_names
        intent_descriptions = tuple(
            " ".join((d.description or "").split()).strip()
            for d in details
            if (d.description or "").strip()
        )
        intent_llm_descriptions = tuple(
            " ".join((d.llm_description or "").split()).strip()
            for d in details
            if (d.llm_description or "").strip()
        )
        intent_evidence = tuple(
            " ".join((d.evidence or "").split()).strip()
            for d in details
            if (d.evidence or "").strip()
        )
        one_liner = format_one_liner_string(
            project_id=item.ctx.project_id,
            recipient_name=recipient_name,
            recipient_url=recipient_url,
            context_label=context_label,
            initial_date=initial_date,
            latest_date=latest_date,
            stale_with_open_agenda=stale_open,
            open_agenda_note=open_note,
            summary=summary,
            conversation_id=item.ctx.conversation_id,
            thread_external_id=item.thread_external_id,
            initial_message_id=initial_msg_id,
            latest_message_id=latest_msg_id,
        )
        return ConversationOneLinerRecord(
            conversation_id=item.ctx.conversation_id,
            project_id=item.ctx.project_id,
            thread_external_id=item.thread_external_id,
            thread_external_namespace=item.thread_external_namespace,
            subject=item.ctx.subject,
            recipient_name=recipient_name,
            recipient_linkedin_url=recipient_url,
            recipient_person_id=recipient_person_id,
            recipient_identity_id=recipient_id,
            intent_ids=intent_ids,
            intent_names=intent_names,
            intents=details,
            intent_descriptions=intent_descriptions,
            intent_llm_descriptions=intent_llm_descriptions,
            intent_evidence=intent_evidence,
            event_names=item.event_names,
            is_spam=item.is_spam,
            initial_contact_date=initial_date,
            initial_message_id=initial_msg_id,
            latest_message_date=latest_date,
            latest_message_id=latest_msg_id,
            days_since_latest=days_since,
            last_message_from=last_from,
            last_message_direction=last_dir,
            message_count=len(item.ctx.messages),
            context_label=context_label,
            action_owner=action_owner,
            action_status=action_status,
            action_summary=action_summary,
            action_evidence_message_id=item.action_evidence_message_id,
            stale_with_open_agenda=stale_open,
            open_agenda_note=open_note,
            summary=summary,
            one_liner=one_liner,
        )

    def _call_openai(
        self,
        *,
        item: ConversationOneLinerInput,
        recipient_name: str,
        recipient_url: Optional[str],
        context_label: str,
        initial_date: str,
        latest_date: str,
        days_since: int,
        last_from: str,
        today_iso: str,
    ) -> tuple[str, bool, str]:
        transcript = item.ctx.format_transcript(max_chars=10000) or "(no messages)"
        system_prompt = (
            "You create ultra-concise executive CRM report entries from LinkedIn conversations.\n"
            "Return ONLY valid JSON with these exact keys:\n"
            "{\n"
            '  "summary": "<crisp <=18-word phrase stating the exact topic, offer, ask, or outcome>",\n'
            '  "stale_with_open_agenda": true|false,\n'
            '  "open_agenda_note": "<short 2-8 word status, e.g. Awaiting speaker fee reply or Closed cleanly>"\n'
            "}\n\n"
            "Strict writing rules for summary:\n"
            "- NEVER write filler like 'Conversation initiated with', 'This conversation is about', 'Reached out regarding', 'In this thread', or repeat the recipient name or dates.\n"
            "- Start directly with the substance using a punchy verb or noun phrase (e.g., 'Invited Zack to keynote Global AI Summit (Oct); asked about speaker fees').\n\n"
            "Rules for stale_with_open_agenda:\n"
            f"- Today is {today_iso}. Latest message was on {latest_date} ({days_since} days ago; stale threshold: {self.stale_days} days; last speaker: {last_from}).\n"
            "- Set stale_with_open_agenda=true ONLY when there is an unanswered question, pending intro/scheduling, or unresolved ask AND the thread has stalled (>= stale threshold days or awaiting reply).\n"
            "- Set stale_with_open_agenda=false if unsolicited spam/pitch with no action needed, a concluded thread, or active recent outreach."
        )
        action_context_line = ""
        if (
            item.last_message_direction is not None
            or item.action_summary is not None
            or item.action_assignment_source in ("ai", "human")
            or item.action_confidence is not None
        ):
            action_context_line = (
                f"Persisted Action State: owner={item.action_owner or 'none'}, "
                f"status={item.action_status or 'no_action'}, "
                f"summary={item.action_summary or 'N/A'}\n"
            )
        user_prompt = (
            f"Recipient: {recipient_name}\n"
            f"LinkedIn URL: {recipient_url or 'N/A'}\n"
            f"Schema Context (enrichment.intents / events / spam): {context_label}\n"
            f"{action_context_line}"
            f"Initial Contact: {initial_date}\n"
            f"Latest Message: {latest_date} ({days_since} days ago, last speaker: {last_from})\n\n"
            f"Transcript:\n{transcript}"
        )
        body = {
            "model": self.config.model,
            "temperature": 0.2,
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
            context_label=f"one_liner:{item.ctx.conversation_id}",
        )
        raw_content = (payload.get("choices") or [{}])[0].get("message", {}).get("content", "")
        if not raw_content:
            raise ValueError("OpenAI returned empty content")
        parsed = json.loads(_strip_json_fences(raw_content))

        summary = clean_summary_text(str(parsed.get("summary") or "")) or "No summary."
        stale_open = bool(parsed.get("stale_with_open_agenda", False))
        open_note = " ".join(str(parsed.get("open_agenda_note") or "").split()).strip() or (
            "Open follow-up stalled" if stale_open else "No open agenda"
        )
        return summary, stale_open, open_note

    def _fallback_summary(
        self,
        *,
        item: ConversationOneLinerInput,
        days_since: int,
        last_from: str,
    ) -> tuple[str, bool, str]:
        if not item.ctx.messages:
            return "No message content captured.", False, "No messages"
        latest_msg = item.ctx.messages[-1]
        preview = " ".join(latest_msg.content.split())[:140]
        is_question = "?" in latest_msg.content
        inquiry_prefixes = (
            "speaking_request",
            "advisory_request",
            "media_request",
            "business_opportunity",
            "consulting_request",
            "engagement_coordination",
            "commercial_admin",
        )
        has_open_intent = any(
            iid == prefix or iid.startswith(f"{prefix}.")
            for iid in item.intent_ids
            for prefix in inquiry_prefixes
        )
        stale_open = (not item.is_spam) and days_since >= self.stale_days and (
            is_question
            or last_from.startswith("Recipient")
            or has_open_intent
        )
        note = (
            f"Inactive {days_since}d with open inquiry"
            if stale_open
            else (f"Inactive {days_since}d" if days_since >= self.stale_days else "Recent / closed")
        )
        return preview, stale_open, note
