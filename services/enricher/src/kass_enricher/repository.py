from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional, Protocol

from kass_canonical import (
    ConversationAssessment,
    ConversationEvent,
    ConversationIntent,
    Event,
    Intent,
    NotificationAssessment,
    NotificationIntent,
    Person,
    ReplySuggestion,
)
from kass_contracts import (
    AssignmentSource,
    EnrichmentChange,
    best_person_display_name,
    normalize_linkedin_profile_url,
)
from kass_enricher.models import (
    CONVERSATION_ENRICHMENT_PIPELINE,
    DEFAULT_INTENTS,
    NOTIFICATION_ENRICHMENT_PIPELINE,
    PERSON_RESOLUTION_PIPELINE,
    ActionAssessmentResult,
    ConversationContext,
    EventCorrelationMatch,
    NotificationContext,
    SpamAssessmentResult,
    UnresolvedIdentity,
    is_other_review_intent,
)
from kass_enricher.pipelines.event_correlator import normalize_event_name


def _normalize_key(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    normalized_url = normalize_linkedin_profile_url(value)
    if normalized_url and ("://" in normalized_url or "/" in value):
        return normalized_url.lower().rstrip("/")
    cleaned = value.strip().lower().rstrip("/")
    return cleaned or None


class EnrichmentRepository(Protocol):
    def list_enabled_intents(self) -> list[Intent]: ...

    def find_identities_needing_resolution(
        self,
        *,
        project_id: Optional[str] = None,
        force: bool = False,
        limit: int = 200,
    ) -> list[UnresolvedIdentity]: ...

    def resolve_identity_to_person(
        self,
        identity: UnresolvedIdentity,
        *,
        source: AssignmentSource,
        model_or_rule_version: str,
    ) -> tuple[Person, Optional[EnrichmentChange]]: ...

    def mark_identity_failed(
        self,
        identity: UnresolvedIdentity,
        *,
        error_message: str,
        model_or_rule_version: str,
    ) -> None: ...

    def find_conversations_needing_enrichment(
        self,
        *,
        project_id: Optional[str] = None,
        force: bool = False,
        limit: int = 50,
    ) -> list[ConversationContext]: ...

    def get_conversation_context(
        self, conversation_id: str
    ) -> Optional[ConversationContext]: ...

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
    ) -> EnrichmentChange | None: ...

    def sync_non_human_intents(
        self,
        *,
        conversation_id: str,
        keep_intent_ids: list[str],
        project_id: str,
        input_revision: int,
        source: AssignmentSource,
        model_or_rule_version: str,
    ) -> list[EnrichmentChange]: ...

    def record_spam_assessment(
        self,
        *,
        conversation_id: str,
        project_id: str,
        input_revision: int,
        assessment: SpamAssessmentResult,
        source: AssignmentSource,
        model_or_rule_version: str,
    ) -> EnrichmentChange | None: ...

    def record_action_assessment(
        self,
        *,
        conversation_id: str,
        project_id: str,
        input_revision: int,
        action: ActionAssessmentResult,
        source: AssignmentSource,
        model_or_rule_version: str,
    ) -> EnrichmentChange | None: ...

    def record_event_correlation(
        self,
        *,
        conversation_id: str,
        project_id: str,
        input_revision: int,
        match: EventCorrelationMatch,
        source: AssignmentSource,
        model_or_rule_version: str,
    ) -> EnrichmentChange | None: ...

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
    ) -> EnrichmentChange | None: ...

    def mark_conversation_enriched(
        self,
        ctx: ConversationContext,
        *,
        status: str,
        model_or_rule_version: str,
        error_message: Optional[str] = None,
    ) -> None: ...

    def find_notifications_needing_enrichment(
        self,
        *,
        project_id: Optional[str] = None,
        force: bool = False,
        limit: int = 50,
    ) -> list[NotificationContext]: ...

    def get_notification_context(
        self, notification_id: str
    ) -> Optional[NotificationContext]: ...

    def assign_notification_intent(
        self,
        *,
        notification_id: str,
        intent_id: str,
        source: AssignmentSource,
        input_revision: int,
        project_id: str = "Default",
        confidence: Optional[float] = None,
        evidence: Optional[str] = None,
        llm_description: Optional[str] = None,
        model_or_rule_version: Optional[str] = None,
    ) -> EnrichmentChange | None: ...

    def sync_non_human_notification_intents(
        self,
        *,
        notification_id: str,
        keep_intent_ids: list[str],
        project_id: str,
        input_revision: int,
        source: AssignmentSource,
        model_or_rule_version: str,
    ) -> list[EnrichmentChange]: ...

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
    ) -> list[EnrichmentChange]: ...

    def mark_notification_enriched(
        self,
        ctx: NotificationContext,
        *,
        status: str,
        model_or_rule_version: str,
        error_message: Optional[str] = None,
    ) -> None: ...


class InMemoryEnrichmentRepository:
    """In-memory enrichment store supporting unit tests and all EnrichmentRepository operations."""

    def __init__(self, *, seed_default_intents: bool = False) -> None:
        self.intents: dict[str, Intent] = {}
        self.conversation_intents: dict[str, list[ConversationIntent]] = {}
        self.conversation_assessments: dict[str, ConversationAssessment] = {}
        self.conversation_actions: dict[str, dict[str, Any]] = {}
        self.notification_intents: dict[str, list[NotificationIntent]] = {}
        self.notification_assessments: dict[str, NotificationAssessment] = {}
        self.events: dict[str, Event] = {}
        self.conversation_events: dict[str, list[ConversationEvent]] = {}
        self.reply_suggestions: dict[str, list[ReplySuggestion]] = {}
        self.people: dict[str, Person] = {}
        self.identities: dict[str, UnresolvedIdentity] = {}
        self.conversations: dict[str, ConversationContext] = {}
        self.notifications: dict[str, NotificationContext] = {}
        self.entity_state: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.changes: list[EnrichmentChange] = []
        self._revision_by_conv: dict[str, int] = {}
        self._revision_by_entity: dict[tuple[str, str], int] = {}

        if seed_default_intents:
            for intent_id, name, desc in DEFAULT_INTENTS:
                self.register_intent(Intent(id=intent_id, name=name, description=desc))

    def register_intent(self, intent: Intent) -> None:
        self.intents[intent.id] = intent

    def list_enabled_intents(self) -> list[Intent]:
        return [i for i in self.intents.values() if i.enabled]

    def add_identity(self, identity: UnresolvedIdentity) -> None:
        self.identities[identity.identity_id] = identity

    def add_conversation(self, ctx: ConversationContext) -> None:
        self.conversations[ctx.conversation_id] = ctx

    def add_notification(self, ctx: NotificationContext) -> None:
        self.notifications[ctx.notification_id] = ctx

    def _next_rev(self, entity_type: str, entity_id: str) -> int:
        if entity_type == "Conversation":
            rev = self._revision_by_conv.get(entity_id, 0) + 1
            self._revision_by_conv[entity_id] = rev
            return rev
        key = (entity_type, entity_id)
        rev = self._revision_by_entity.get(key, 0) + 1
        self._revision_by_entity[key] = rev
        return rev

    def _emit(self, change: EnrichmentChange) -> EnrichmentChange:
        self.changes.append(change)
        return change

    def find_identities_needing_resolution(
        self,
        *,
        project_id: Optional[str] = None,
        force: bool = False,
        limit: int = 200,
    ) -> list[UnresolvedIdentity]:
        results: list[UnresolvedIdentity] = []
        for ident in self.identities.values():
            if project_id and ident.project_id != project_id:
                continue
            if ident.identity_type != "person":
                continue
            state = self.entity_state.get(
                ("PlatformIdentity", ident.identity_id, PERSON_RESOLUTION_PIPELINE)
            )
            if force or (ident.person_id is None and (state is None or state["status"] == "failed")):
                results.append(ident)
            if len(results) >= limit:
                break
        return results

    def resolve_identity_to_person(
        self,
        identity: UnresolvedIdentity,
        *,
        source: AssignmentSource,
        model_or_rule_version: str,
    ) -> tuple[Person, Optional[EnrichmentChange]]:
        if identity.identity_type != "person":
            raise ValueError("Cannot create Person for non-person identity")

        if identity.person_id and identity.person_id in self.people:
            person = self.people[identity.person_id]
            self.entity_state[
                ("PlatformIdentity", identity.identity_id, PERSON_RESOLUTION_PIPELINE)
            ] = {
                "project_id": identity.project_id,
                "last_enriched_input_revision": 1,
                "status": "succeeded",
                "model_or_rule_version": model_or_rule_version,
            }
            return person, None

        # Deterministic match within same project on strong external handles only (never display_name)
        matched_person_id: Optional[str] = None
        target_profile = _normalize_key(identity.profile_url)
        target_vanity = _normalize_key(identity.vanity_name)
        target_ext = set(identity.external_ids)

        for other in self.identities.values():
            if other.project_id != identity.project_id or not other.person_id:
                continue
            if target_profile and _normalize_key(other.profile_url) == target_profile:
                matched_person_id = other.person_id
                break
            if target_vanity and _normalize_key(other.vanity_name) == target_vanity:
                matched_person_id = other.person_id
                break
            if target_ext and (target_ext & set(other.external_ids)):
                matched_person_id = other.person_id
                break

        if matched_person_id and matched_person_id in self.people:
            person = self.people[matched_person_id]
        else:
            name = best_person_display_name(
                display_name=identity.display_name,
                vanity_name=identity.vanity_name,
                username=identity.username,
                profile_url=identity.profile_url,
                fallback_id=identity.identity_id,
            )
            person = Person(name=name, project_id=identity.project_id)
            self.people[person.id] = person

        self.identities[identity.identity_id] = UnresolvedIdentity(
            identity_id=identity.identity_id,
            project_id=identity.project_id,
            platform_id=identity.platform_id,
            person_id=person.id,
            identity_type=identity.identity_type,
            username=identity.username,
            vanity_name=identity.vanity_name,
            display_name=identity.display_name,
            profile_url=identity.profile_url,
            external_ids=identity.external_ids,
        )
        self.entity_state[
            ("PlatformIdentity", identity.identity_id, PERSON_RESOLUTION_PIPELINE)
        ] = {
            "project_id": identity.project_id,
            "last_enriched_input_revision": 1,
            "status": "succeeded",
            "model_or_rule_version": model_or_rule_version,
        }
        change = self._emit(
            EnrichmentChange(
                entity_type="PlatformIdentity",
                entity_id=identity.identity_id,
                enrichment_type="person_resolution",
                revision=self._next_rev("PlatformIdentity", identity.identity_id),
                input_revision=1,
                assignment_source=source,
                project_id=identity.project_id,
                confidence=1.0,
                model_or_rule_version=model_or_rule_version,
                evidence=f"person_id={person.id}",
            )
        )
        return person, change

    def mark_identity_failed(
        self,
        identity: UnresolvedIdentity,
        *,
        error_message: str,
        model_or_rule_version: str,
    ) -> None:
        self.entity_state[
            ("PlatformIdentity", identity.identity_id, PERSON_RESOLUTION_PIPELINE)
        ] = {
            "project_id": identity.project_id,
            "last_enriched_input_revision": 0,
            "status": "failed",
            "error_message": error_message,
            "model_or_rule_version": model_or_rule_version,
        }

    def find_conversations_needing_enrichment(
        self,
        *,
        project_id: Optional[str] = None,
        force: bool = False,
        limit: int = 50,
    ) -> list[ConversationContext]:
        results: list[ConversationContext] = []
        for ctx in self.conversations.values():
            if project_id and ctx.project_id != project_id:
                continue
            state = self.entity_state.get(
                ("Conversation", ctx.conversation_id, CONVERSATION_ENRICHMENT_PIPELINE)
            )
            needs = (
                force
                or state is None
                or state["status"] == "failed"
                or ctx.revision > state.get("last_enriched_input_revision", 0)
                or (
                    state.get("last_source_updated_at") is not None
                    and ctx.latest_source_updated_at > state["last_source_updated_at"]
                )
            )
            if needs:
                results.append(ctx)
            if limit > 0 and len(results) >= limit:
                break
        return results

    def get_conversation_context(
        self, conversation_id: str
    ) -> Optional[ConversationContext]:
        return self.conversations.get(conversation_id)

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
        intent = self.intents.get(intent_id)
        if intent is None or not intent.enabled:
            raise ValueError(f"Intent '{intent_id}' is missing or disabled")

        stored_llm_desc = (
            (llm_description.strip() or None)
            if (llm_description and is_other_review_intent(intent_id))
            else None
        )
        existing = self.conversation_intents.setdefault(conversation_id, [])
        for current in existing:
            if current.intent_id == intent_id:
                if (
                    current.assignment_source == AssignmentSource.HUMAN.value
                    and source != AssignmentSource.HUMAN
                ):
                    return None
                if (
                    current.assignment_source == source.value
                    and current.confidence == confidence
                    and current.evidence == evidence
                    and current.llm_description == stored_llm_desc
                ):
                    return None
                current.assignment_source = source.value
                current.confidence = confidence
                current.evidence = evidence
                current.llm_description = stored_llm_desc
                break
        else:
            existing.append(
                ConversationIntent(
                    conversation_id=conversation_id,
                    intent_id=intent_id,
                    assignment_source=source.value,
                    confidence=confidence,
                    evidence=evidence,
                    llm_description=stored_llm_desc,
                )
            )

        return self._emit(
            EnrichmentChange(
                entity_type="Conversation",
                entity_id=conversation_id,
                enrichment_type="intent",
                revision=self._next_rev("Conversation", conversation_id),
                input_revision=input_revision,
                assignment_source=source,
                project_id=project_id,
                confidence=confidence,
                model_or_rule_version=model_or_rule_version,
                evidence=stored_llm_desc or evidence,
            )
        )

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
        keep = set(keep_intent_ids)
        current_list = self.conversation_intents.get(conversation_id, [])
        if not current_list:
            return []
        retained: list[ConversationIntent] = []
        removed: list[str] = []
        for row in current_list:
            if row.assignment_source == AssignmentSource.HUMAN.value or row.intent_id in keep:
                retained.append(row)
            else:
                removed.append(row.intent_id)
        if not removed:
            return []
        self.conversation_intents[conversation_id] = retained
        changes: list[EnrichmentChange] = []
        for old_id in removed:
            changes.append(
                self._emit(
                    EnrichmentChange(
                        entity_type="Conversation",
                        entity_id=conversation_id,
                        enrichment_type="intent",
                        revision=self._next_rev("Conversation", conversation_id),
                        input_revision=input_revision,
                        assignment_source=source,
                        project_id=project_id,
                        model_or_rule_version=model_or_rule_version,
                        evidence=f"removed stale intent: {old_id}",
                    )
                )
            )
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
        current = self.conversation_assessments.get(conversation_id)
        if current is not None:
            if (
                current.spam_assignment_source == AssignmentSource.HUMAN.value
                and source != AssignmentSource.HUMAN
            ):
                return None
            if (
                current.is_spam == assessment.is_spam
                and current.spam_assignment_source == source.value
                and current.spam_confidence == assessment.confidence
            ):
                return None

        self.conversation_assessments[conversation_id] = ConversationAssessment(
            conversation_id=conversation_id,
            is_spam=assessment.is_spam,
            spam_confidence=assessment.confidence,
            spam_reason=assessment.reason,
            spam_assignment_source=source.value,
            project_id=project_id,
        )
        return self._emit(
            EnrichmentChange(
                entity_type="Conversation",
                entity_id=conversation_id,
                enrichment_type="spam_assessment",
                revision=self._next_rev("Conversation", conversation_id),
                input_revision=input_revision,
                assignment_source=source,
                project_id=project_id,
                confidence=assessment.confidence,
                model_or_rule_version=model_or_rule_version,
                evidence=assessment.reason,
            )
        )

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
        current = self.conversation_actions.get(conversation_id)
        if current is not None:
            if (
                current.get("action_assignment_source") == AssignmentSource.HUMAN.value
                and source != AssignmentSource.HUMAN
            ):
                return None
            if (
                current.get("action_owner") == action.action_owner
                and current.get("action_status") == action.action_status
                and current.get("action_summary") == action.action_summary
                and current.get("action_evidence_message_id") == action.action_evidence_message_id
                and current.get("last_message_direction") == action.last_message_direction
                and current.get("action_assignment_source") == source.value
            ):
                return None

        self.conversation_actions[conversation_id] = {
            "conversation_id": conversation_id,
            "project_id": project_id,
            "action_owner": action.action_owner,
            "action_status": action.action_status,
            "action_summary": action.action_summary,
            "action_evidence_message_id": action.action_evidence_message_id,
            "action_due_at": action.action_due_at,
            "last_message_direction": action.last_message_direction,
            "action_assignment_source": source.value,
            "action_confidence": action.confidence,
        }
        return self._emit(
            EnrichmentChange(
                entity_type="Conversation",
                entity_id=conversation_id,
                enrichment_type="action_assessment",
                revision=self._next_rev("Conversation", conversation_id),
                input_revision=input_revision,
                assignment_source=source,
                project_id=project_id,
                confidence=action.confidence,
                model_or_rule_version=model_or_rule_version,
                evidence=action.action_summary,
            )
        )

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
        canon_name, norm_key, resolved_org = normalize_event_name(
            match.name, match.organization
        )
        if not canon_name or not norm_key:
            return None
        event = next(
            (
                ev
                for ev in self.events.values()
                if normalize_event_name(ev.name, ev.organization)[1] == norm_key
            ),
            None,
        )
        if event is None:
            event = Event(
                name=canon_name,
                organization=resolved_org,
                location=match.location,
            )
            self.events[event.id] = event

        existing = self.conversation_events.setdefault(conversation_id, [])
        for current in existing:
            if current.event_id == event.id:
                if (
                    current.assignment_source == AssignmentSource.HUMAN.value
                    and source != AssignmentSource.HUMAN
                ):
                    return None
                if current.assignment_source == source.value and current.confidence == match.confidence:
                    return None
                current.assignment_source = source.value
                current.confidence = match.confidence
                current.evidence = match.evidence
                break
        else:
            existing.append(
                ConversationEvent(
                    conversation_id=conversation_id,
                    event_id=event.id,
                    assignment_source=source.value,
                    confidence=match.confidence,
                    evidence=match.evidence,
                )
            )

        return self._emit(
            EnrichmentChange(
                entity_type="Conversation",
                entity_id=conversation_id,
                enrichment_type="event_correlation",
                revision=self._next_rev("Conversation", conversation_id),
                input_revision=input_revision,
                assignment_source=source,
                project_id=project_id,
                confidence=match.confidence,
                model_or_rule_version=model_or_rule_version,
                evidence=match.evidence or event.name,
            )
        )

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
        suggestions = self.reply_suggestions.setdefault(conversation_id, [])
        if suggestions and suggestions[-1].draft_text == draft_text:
            return None
        suggestions.append(
            ReplySuggestion(
                conversation_id=conversation_id,
                draft_text=draft_text,
                rationale=rationale,
                assignment_source=source.value,
                project_id=project_id,
            )
        )
        return self._emit(
            EnrichmentChange(
                entity_type="Conversation",
                entity_id=conversation_id,
                enrichment_type="reply_suggestion",
                revision=self._next_rev("Conversation", conversation_id),
                input_revision=input_revision,
                assignment_source=source,
                project_id=project_id,
                model_or_rule_version=model_or_rule_version,
                evidence=rationale,
            )
        )

    def mark_conversation_enriched(
        self,
        ctx: ConversationContext,
        *,
        status: str,
        model_or_rule_version: str,
        error_message: Optional[str] = None,
    ) -> None:
        self.entity_state[
            ("Conversation", ctx.conversation_id, CONVERSATION_ENRICHMENT_PIPELINE)
        ] = {
            "project_id": ctx.project_id,
            "last_enriched_input_revision": ctx.revision if status == "succeeded" else 0,
            "last_source_updated_at": ctx.latest_source_updated_at if status == "succeeded" else None,
            "status": status,
            "error_message": error_message,
            "model_or_rule_version": model_or_rule_version,
            "updated_at": datetime.now(timezone.utc),
        }

    def find_notifications_needing_enrichment(
        self,
        *,
        project_id: Optional[str] = None,
        force: bool = False,
        limit: int = 50,
    ) -> list[NotificationContext]:
        candidates: list[NotificationContext] = []
        for ctx in self.notifications.values():
            if project_id and ctx.project_id != project_id:
                continue
            if not force:
                state = self.entity_state.get(
                    ("Notification", ctx.notification_id, NOTIFICATION_ENRICHMENT_PIPELINE)
                )
                if state and state["status"] == "succeeded":
                    last_rev = int(state.get("last_enriched_input_revision") or 0)
                    last_src_ts = state.get("last_source_updated_at")
                    same_rev = ctx.revision <= last_rev
                    same_ts = (
                        last_src_ts is not None and ctx.latest_source_updated_at <= last_src_ts
                    )
                    if same_rev and same_ts:
                        continue
            candidates.append(ctx)
        candidates.sort(key=lambda c: (c.latest_source_updated_at, c.notification_id), reverse=True)
        return candidates[:limit] if limit > 0 else candidates

    def get_notification_context(
        self, notification_id: str
    ) -> Optional[NotificationContext]:
        return self.notifications.get(notification_id)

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
        intent = self.intents.get(intent_id)
        if intent is None or not intent.enabled:
            raise ValueError(f"Intent '{intent_id}' is missing or disabled")
        stored_llm_desc = (
            (llm_description.strip() or None)
            if (llm_description and is_other_review_intent(intent_id))
            else None
        )
        existing = self.notification_intents.setdefault(notification_id, [])
        for current in existing:
            if current.intent_id == intent_id:
                if (
                    current.assignment_source == AssignmentSource.HUMAN.value
                    and source != AssignmentSource.HUMAN
                ):
                    return None
                if (
                    current.assignment_source == source.value
                    and current.confidence == confidence
                    and current.evidence == evidence
                    and current.llm_description == stored_llm_desc
                ):
                    return None
                current.assignment_source = source.value
                current.confidence = confidence
                current.evidence = evidence
                current.llm_description = stored_llm_desc
                break
        else:
            existing.append(
                NotificationIntent(
                    notification_id=notification_id,
                    intent_id=intent_id,
                    assignment_source=source.value,
                    confidence=confidence,
                    evidence=evidence,
                    llm_description=stored_llm_desc,
                )
            )
        return self._emit(
            EnrichmentChange(
                entity_type="Notification",
                entity_id=notification_id,
                enrichment_type="intent",
                revision=self._next_rev("Notification", notification_id),
                input_revision=input_revision,
                assignment_source=source,
                project_id=project_id,
                confidence=confidence,
                model_or_rule_version=model_or_rule_version,
                evidence=stored_llm_desc or evidence,
            )
        )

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
        keep = set(keep_intent_ids)
        current_list = self.notification_intents.get(notification_id, [])
        if not current_list:
            return []
        retained: list[NotificationIntent] = []
        removed: list[str] = []
        for row in current_list:
            if row.assignment_source == AssignmentSource.HUMAN.value or row.intent_id in keep:
                retained.append(row)
            else:
                removed.append(row.intent_id)
        if not removed:
            return []
        self.notification_intents[notification_id] = retained
        changes: list[EnrichmentChange] = []
        for old_id in removed:
            changes.append(
                self._emit(
                    EnrichmentChange(
                        entity_type="Notification",
                        entity_id=notification_id,
                        enrichment_type="intent",
                        revision=self._next_rev("Notification", notification_id),
                        input_revision=input_revision,
                        assignment_source=source,
                        project_id=project_id,
                        model_or_rule_version=model_or_rule_version,
                        evidence=f"removed stale intent: {old_id}",
                    )
                )
            )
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
        existing = self.notification_assessments.get(notification_id)
        if existing is not None:
            if (
                existing.spam_assignment_source == AssignmentSource.HUMAN.value
                and source != AssignmentSource.HUMAN
            ):
                spam = SpamAssessmentResult(
                    is_spam=existing.is_spam,
                    confidence=existing.spam_confidence,
                    reason=existing.spam_reason,
                )
                spam_src = AssignmentSource.HUMAN
            else:
                spam_src = source
        else:
            spam_src = source

        spam_unchanged = (
            existing is not None
            and existing.is_spam == spam.is_spam
            and existing.spam_assignment_source == spam_src.value
            and existing.spam_confidence == spam.confidence
            and existing.spam_reason == spam.reason
        )
        action_unchanged = (
            existing is not None
            and existing.action_owner == action.action_owner
            and existing.action_status == action.action_status
            and existing.action_summary == action.action_summary
        )
        if spam_unchanged and action_unchanged:
            return []

        self.notification_assessments[notification_id] = NotificationAssessment(
            notification_id=notification_id,
            is_spam=spam.is_spam,
            spam_confidence=spam.confidence,
            spam_reason=spam.reason,
            spam_assignment_source=spam_src.value,
            action_owner=action.action_owner,
            action_status=action.action_status,
            action_summary=action.action_summary,
            project_id=project_id,
        )
        emitted: list[EnrichmentChange] = []
        if not spam_unchanged:
            emitted.append(
                self._emit(
                    EnrichmentChange(
                        entity_type="Notification",
                        entity_id=notification_id,
                        enrichment_type="spam_assessment",
                        revision=self._next_rev("Notification", notification_id),
                        input_revision=input_revision,
                        assignment_source=spam_src,
                        project_id=project_id,
                        confidence=spam.confidence,
                        model_or_rule_version=model_or_rule_version,
                        evidence=spam.reason,
                    )
                )
            )
        if not action_unchanged:
            emitted.append(
                self._emit(
                    EnrichmentChange(
                        entity_type="Notification",
                        entity_id=notification_id,
                        enrichment_type="action_assessment",
                        revision=self._next_rev("Notification", notification_id),
                        input_revision=input_revision,
                        assignment_source=source,
                        project_id=project_id,
                        confidence=action.confidence,
                        model_or_rule_version=model_or_rule_version,
                        evidence=action.action_summary,
                    )
                )
            )
        return emitted

    def mark_notification_enriched(
        self,
        ctx: NotificationContext,
        *,
        status: str,
        model_or_rule_version: str,
        error_message: Optional[str] = None,
    ) -> None:
        self.entity_state[
            ("Notification", ctx.notification_id, NOTIFICATION_ENRICHMENT_PIPELINE)
        ] = {
            "project_id": ctx.project_id,
            "last_enriched_input_revision": ctx.revision if status == "succeeded" else 0,
            "last_source_updated_at": ctx.latest_source_updated_at if status == "succeeded" else None,
            "status": status,
            "error_message": error_message,
            "model_or_rule_version": model_or_rule_version,
            "updated_at": datetime.now(timezone.utc),
        }
