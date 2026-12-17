from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Optional

from kass_canonical import Intent
from kass_contracts import AssignmentSource, EnrichmentChange
from kass_enricher.models import (
    ConversationContext,
    EnrichmentScanSummary,
    NotificationContext,
)


logger = logging.getLogger(__name__)
from kass_enricher.openai_client import (
    OpenAIConfig,
    OpenAIConversationAnalysis,
    OpenAIConversationAnalyzer,
)
from kass_enricher.pipelines.action_classifier import ActionClassifier
from kass_enricher.pipelines.event_correlator import EventCorrelator
from kass_enricher.pipelines.intent_classifier import IntentClassifier, RULE_MODEL_VERSION
from kass_enricher.pipelines.person_resolver import (
    PERSON_RESOLVER_VERSION,
    PersonResolver,
)
from kass_enricher.pipelines.person_name_normalizer import PersonNameNormalizer
from kass_enricher.pipelines.reply_suggester import ReplySuggester
from kass_enricher.repository import EnrichmentRepository


class EnricherService:
    """Applies enrichment pipelines without mutating canonical source content."""

    def __init__(
        self,
        repository: EnrichmentRepository,
        *,
        openai_analyzer: Optional[OpenAIConversationAnalyzer] = None,
        intent_classifier: Optional[IntentClassifier] = None,
        person_resolver: Optional[PersonResolver] = None,
        person_name_normalizer: Optional[PersonNameNormalizer] = None,
        event_correlator: Optional[EventCorrelator] = None,
        reply_suggester: Optional[ReplySuggester] = None,
        action_classifier: Optional[ActionClassifier] = None,
    ) -> None:
        self.repository = repository
        self.openai_analyzer = openai_analyzer
        self.intent_classifier = intent_classifier or IntentClassifier()
        self.person_resolver = person_resolver or PersonResolver()
        self.person_name_normalizer = person_name_normalizer or PersonNameNormalizer()
        self.event_correlator = event_correlator or EventCorrelator()
        self.reply_suggester = reply_suggester or ReplySuggester()
        self.action_classifier = action_classifier or ActionClassifier()

    @classmethod
    def from_env(cls, repository: EnrichmentRepository) -> EnricherService:
        cfg = OpenAIConfig.from_env()
        analyzer = OpenAIConversationAnalyzer(cfg) if cfg.enabled else None
        return cls(repository=repository, openai_analyzer=analyzer)

    @property
    def active_model_version(self) -> str:
        if self.openai_analyzer and self.openai_analyzer.config.enabled:
            return f"openai:{self.openai_analyzer.config.model}"
        return RULE_MODEL_VERSION

    def record_intent_classifications(
        self,
        *,
        conversation_id: str,
        input_revision: int,
        intent_ids: list[str],
        source: AssignmentSource,
        project_id: str = "Default",
        confidence: float | None = None,
        evidence: str | None = None,
        llm_description: str | None = None,
        model_or_rule_version: str | None = None,
    ) -> list[EnrichmentChange]:
        """Associate one or more valid intentions without deleting prior conversation intentions."""
        emitted: list[EnrichmentChange] = []
        for intent_id in intent_ids:
            change = self.repository.assign_intent(
                conversation_id=conversation_id,
                intent_id=intent_id,
                source=source,
                input_revision=input_revision,
                project_id=project_id,
                confidence=confidence,
                evidence=evidence,
                llm_description=llm_description,
                model_or_rule_version=model_or_rule_version,
            )
            if change is not None:
                emitted.append(change)
        return emitted

    def enrich_conversation(
        self,
        ctx: ConversationContext,
        *,
        enabled_intents: Optional[list[Intent]] = None,
    ) -> list[EnrichmentChange]:
        """Run intent + spam meta + event correlation + reply drafting for a conversation."""
        intents = (
            enabled_intents
            if enabled_intents is not None
            else self.repository.list_enabled_intents()
        )
        emitted: list[EnrichmentChange] = []
        version = self.active_model_version

        try:
            ai_analysis: Optional[OpenAIConversationAnalysis] = None
            if self.openai_analyzer and self.openai_analyzer.config.enabled:
                ai_analysis = self.openai_analyzer.analyze_conversation(ctx, intents)

            classification = self.intent_classifier.classify(
                ctx, intents, ai_analysis=ai_analysis
            )
            version = classification.model_or_rule_version

            for match in classification.intents:
                change = self.repository.assign_intent(
                    conversation_id=ctx.conversation_id,
                    intent_id=match.intent_id,
                    source=classification.assignment_source,
                    input_revision=ctx.revision,
                    project_id=ctx.project_id,
                    confidence=match.confidence,
                    evidence=match.evidence,
                    llm_description=match.llm_description,
                    model_or_rule_version=classification.model_or_rule_version,
                )
                if change is not None:
                    emitted.append(change)

            sync_fn = getattr(self.repository, "sync_non_human_intents", None)
            if callable(sync_fn):
                pruned_changes = sync_fn(
                    conversation_id=ctx.conversation_id,
                    keep_intent_ids=[m.intent_id for m in classification.intents],
                    project_id=ctx.project_id,
                    input_revision=ctx.revision,
                    source=classification.assignment_source,
                    model_or_rule_version=classification.model_or_rule_version,
                )
                if pruned_changes:
                    emitted.extend(pruned_changes)

            spam_change = self.repository.record_spam_assessment(
                conversation_id=ctx.conversation_id,
                project_id=ctx.project_id,
                input_revision=ctx.revision,
                assessment=classification.spam,
                source=classification.assignment_source,
                model_or_rule_version=classification.model_or_rule_version,
            )
            if spam_change is not None:
                emitted.append(spam_change)

            action_out = self.action_classifier.classify(
                ctx,
                spam=classification.spam,
                ai_action=ai_analysis.action if ai_analysis is not None else None,
                ai_model=ai_analysis.model if ai_analysis is not None else None,
            )
            record_action_fn = getattr(self.repository, "record_action_assessment", None)
            if callable(record_action_fn):
                action_change = record_action_fn(
                    conversation_id=ctx.conversation_id,
                    project_id=ctx.project_id,
                    input_revision=ctx.revision,
                    action=action_out.action,
                    source=action_out.assignment_source,
                    model_or_rule_version=action_out.model_or_rule_version,
                )
                if action_change is not None:
                    emitted.append(action_change)

            event_result = self.event_correlator.correlate(ctx, ai_analysis=ai_analysis)
            for ev in event_result.events:
                ev_change = self.repository.record_event_correlation(
                    conversation_id=ctx.conversation_id,
                    project_id=ctx.project_id,
                    input_revision=ctx.revision,
                    match=ev,
                    source=event_result.assignment_source,
                    model_or_rule_version=event_result.model_or_rule_version,
                )
                if ev_change is not None:
                    emitted.append(ev_change)

            reply_result = self.reply_suggester.suggest(
                ctx, classification, ai_analysis=ai_analysis
            )
            reply_change = self.repository.record_reply_suggestion(
                conversation_id=ctx.conversation_id,
                project_id=ctx.project_id,
                input_revision=ctx.revision,
                draft_text=reply_result.draft_text,
                rationale=reply_result.rationale,
                source=reply_result.assignment_source,
                model_or_rule_version=reply_result.model_or_rule_version,
            )
            if reply_change is not None:
                emitted.append(reply_change)

            self.repository.mark_conversation_enriched(
                ctx,
                status="succeeded",
                model_or_rule_version=version,
            )
            return emitted
        except Exception as exc:
            logger.error(
                "Conversation enrichment failed (conversation_id=%s, project=%s, model=%s): %s",
                ctx.conversation_id,
                ctx.project_id,
                version,
                exc,
            )
            self.repository.mark_conversation_enriched(
                ctx,
                status="failed",
                model_or_rule_version=version,
                error_message=str(exc),
            )
            raise

    def enrich_notification(
        self,
        ctx: NotificationContext,
        *,
        enabled_intents: Optional[list[Intent]] = None,
    ) -> list[EnrichmentChange]:
        """Run intent + spam meta + action ownership classification for a notification."""
        intents = (
            enabled_intents
            if enabled_intents is not None
            else self.repository.list_enabled_intents()
        )
        emitted: list[EnrichmentChange] = []
        version = self.active_model_version

        try:
            ai_analysis: Optional[OpenAIConversationAnalysis] = None
            if self.openai_analyzer and self.openai_analyzer.config.enabled:
                ai_analysis = self.openai_analyzer.analyze_notification(ctx, intents)

            classification = self.intent_classifier.classify_notification(
                ctx, intents, ai_analysis=ai_analysis
            )
            version = classification.model_or_rule_version

            for match in classification.intents:
                change = self.repository.assign_notification_intent(
                    notification_id=ctx.notification_id,
                    intent_id=match.intent_id,
                    source=classification.assignment_source,
                    input_revision=ctx.revision,
                    project_id=ctx.project_id,
                    confidence=match.confidence,
                    evidence=match.evidence,
                    llm_description=match.llm_description,
                    model_or_rule_version=classification.model_or_rule_version,
                )
                if change is not None:
                    emitted.append(change)

            sync_notif_fn = getattr(
                self.repository, "sync_non_human_notification_intents", None
            )
            if callable(sync_notif_fn):
                pruned = sync_notif_fn(
                    notification_id=ctx.notification_id,
                    keep_intent_ids=[m.intent_id for m in classification.intents],
                    project_id=ctx.project_id,
                    input_revision=ctx.revision,
                    source=classification.assignment_source,
                    model_or_rule_version=classification.model_or_rule_version,
                )
                if pruned:
                    emitted.extend(pruned)

            action_out = self.action_classifier.classify_notification(
                ctx,
                spam=classification.spam,
                ai_action=ai_analysis.action if ai_analysis is not None else None,
                ai_model=ai_analysis.model if ai_analysis is not None else None,
            )
            assess_changes = self.repository.record_notification_assessment(
                notification_id=ctx.notification_id,
                project_id=ctx.project_id,
                input_revision=ctx.revision,
                spam=classification.spam,
                action=action_out.action,
                source=classification.assignment_source,
                model_or_rule_version=action_out.model_or_rule_version,
            )
            if assess_changes:
                emitted.extend(assess_changes)

            self.repository.mark_notification_enriched(
                ctx,
                status="succeeded",
                model_or_rule_version=version,
            )
            return emitted
        except Exception as exc:
            logger.error(
                "Notification enrichment failed (notification_id=%s, project=%s, model=%s): %s",
                ctx.notification_id,
                ctx.project_id,
                version,
                exc,
            )
            self.repository.mark_notification_enriched(
                ctx,
                status="failed",
                model_or_rule_version=version,
                error_message=str(exc),
            )
            raise

    def run_backfill_scan(
        self,
        *,
        project_id: Optional[str] = None,
        force: bool = False,
        stage: str = "all",
        identity_limit: int = 200,
        people_limit: int = 0,
        conversation_limit: int = 50,
        notification_limit: Optional[int] = None,
    ) -> EnrichmentScanSummary:
        """Auto-detect and enrich un-enriched/updated identities, people names, conversations, and notifications."""
        stage_norm = (stage or "all").strip().lower()
        if stage_norm not in ("all", "identities", "conversations", "notifications"):
            raise ValueError(f"Unsupported enrichment stage '{stage}'")

        summary = EnrichmentScanSummary()

        if stage_norm in ("all", "identities"):
            repair_fn = getattr(self.repository, "repair_corrupted_person_names", None)
            if callable(repair_fn):
                repair_fn()

            identities = self.repository.find_identities_needing_resolution(
                project_id=project_id, force=force, limit=identity_limit
            )
            summary.identities_found = len(identities)
            logger.info(
                "Starting backfill scan (stage=%s, project=%s, force=%s, model=%s, identities=%d, conv_limit=%s)",
                stage_norm,
                project_id or "ALL",
                force,
                self.active_model_version,
                summary.identities_found,
                conversation_limit if conversation_limit > 0 else "ALL",
            )
            for ident in identities:
                try:
                    _person, change = self.person_resolver.resolve(self.repository, ident)
                    summary.identities_resolved += 1
                    if change is not None:
                        summary.changes_emitted += 1
                except Exception as exc:
                    summary.identities_failed += 1
                    err_msg = f"identity {ident.identity_id}: {exc}"
                    summary.errors.append(err_msg)
                    logger.error("%s", err_msg)
                    self.repository.mark_identity_failed(
                        ident,
                        error_message=str(exc),
                        model_or_rule_version=PERSON_RESOLVER_VERSION,
                    )

            find_people_fn = getattr(self.repository, "find_people_needing_name_normalization", None)
            apply_people_fn = getattr(self.repository, "apply_person_name_normalizations", None)
            if callable(find_people_fn) and callable(apply_people_fn):
                people_candidates = find_people_fn(
                    project_id=project_id, force=force, limit=people_limit
                )
                summary.people_found = len(people_candidates)
                if summary.people_found > 0:
                    logger.info(
                        "Found %d person(s) needing name normalization.",
                        summary.people_found,
                    )
                    try:
                        norm_results = self.person_name_normalizer.normalize_batch(
                            people_candidates,
                            openai_analyzer=self.openai_analyzer,
                        )
                        norm_changes = apply_people_fn(norm_results)
                        summary.people_normalized = len(norm_results)
                        summary.changes_emitted += len(norm_changes)
                    except Exception as exc:
                        summary.people_failed = len(people_candidates)
                        err_msg = f"person name normalization failed: {exc}"
                        summary.errors.append(err_msg)
                        logger.error("%s", err_msg)
        else:
            logger.info(
                "Starting backfill scan (stage=%s, project=%s, force=%s, model=%s, conv_limit=%s)",
                stage_norm,
                project_id or "ALL",
                force,
                self.active_model_version,
                conversation_limit if conversation_limit > 0 else "ALL",
            )

        enabled_intents = (
            self.repository.list_enabled_intents()
            if stage_norm in ("all", "conversations", "notifications")
            else []
        )

        if stage_norm in ("all", "conversations"):
            conversations = self.repository.find_conversations_needing_enrichment(
                project_id=project_id, force=force, limit=conversation_limit
            )
            summary.conversations_found = len(conversations)
            logger.info(
                "Found %d conversation(s) needing enrichment (%d enabled intents).",
                summary.conversations_found,
                len(enabled_intents),
            )
            for idx, ctx in enumerate(conversations, start=1):
                try:
                    changes = self.enrich_conversation(ctx, enabled_intents=enabled_intents)
                    summary.conversations_enriched += 1
                    summary.changes_emitted += len(changes)
                except Exception as exc:
                    summary.conversations_failed += 1
                    summary.errors.append(f"conversation {ctx.conversation_id}: {exc}")
                if idx == 1 or idx % 10 == 0 or idx == summary.conversations_found:
                    logger.info(
                        "Enrichment progress: %d/%d (succeeded=%d, failed=%d)",
                        idx,
                        summary.conversations_found,
                        summary.conversations_enriched,
                        summary.conversations_failed,
                    )

        if stage_norm in ("all", "notifications"):
            find_notif_fn = getattr(self.repository, "find_notifications_needing_enrichment", None)
            eff_notif_limit = conversation_limit if notification_limit is None else notification_limit
            if callable(find_notif_fn):
                notifications = find_notif_fn(
                    project_id=project_id, force=force, limit=eff_notif_limit
                )
                summary.notifications_found = len(notifications)
                if summary.notifications_found > 0:
                    logger.info(
                        "Found %d notification(s) needing enrichment (%d enabled intents).",
                        summary.notifications_found,
                        len(enabled_intents),
                    )
                for idx, nctx in enumerate(notifications, start=1):
                    try:
                        n_changes = self.enrich_notification(nctx, enabled_intents=enabled_intents)
                        summary.notifications_enriched += 1
                        summary.changes_emitted += len(n_changes)
                    except Exception as exc:
                        summary.notifications_failed += 1
                        summary.errors.append(f"notification {nctx.notification_id}: {exc}")
                    if idx == 1 or idx % 10 == 0 or idx == summary.notifications_found:
                        logger.info(
                            "Notification enrichment progress: %d/%d (succeeded=%d, failed=%d)",
                            idx,
                            summary.notifications_found,
                            summary.notifications_enriched,
                            summary.notifications_failed,
                        )

        summary.completed_at = datetime.now(timezone.utc)
        logger.info(
            "Backfill scan complete: identities=%d/%d failed=%d, people=%d/%d failed=%d, "
            "conversations=%d/%d failed=%d, notifications=%d/%d failed=%d, changes=%d",
            summary.identities_resolved,
            summary.identities_found,
            summary.identities_failed,
            summary.people_normalized,
            summary.people_found,
            summary.people_failed,
            summary.conversations_enriched,
            summary.conversations_found,
            summary.conversations_failed,
            summary.notifications_enriched,
            summary.notifications_found,
            summary.notifications_failed,
            summary.changes_emitted,
        )
        return summary
