from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from kass_contracts import AssignmentSource
from kass_enricher.models import (
    VALID_ACTION_OWNERS,
    VALID_ACTION_STATUSES,
    ActionAssessmentResult,
    ConversationContext,
    NotificationContext,
    SpamAssessmentResult,
)


ACTION_CLASSIFIER_VERSION = "action-rules-v1"


@dataclass(frozen=True)
class ActionClassificationOutput:
    action: ActionAssessmentResult
    assignment_source: AssignmentSource
    model_or_rule_version: str


def determine_last_message_direction(ctx: ConversationContext) -> str:
    """Return 'outbound', 'inbound', or 'unknown' from the latest message author vs owner identities."""
    if not ctx.messages:
        return "unknown"
    last_msg = ctx.messages[-1]
    if not last_msg.author_identity_id:
        return "unknown"
    if ctx.owner_identity_ids and last_msg.author_identity_id in ctx.owner_identity_ids:
        return "outbound"
    if ctx.owner_identity_ids:
        return "inbound"
    return "unknown"


class ActionClassifier:
    """Derives structured action ownership and status from AI analysis or deterministic rules."""

    def classify(
        self,
        ctx: ConversationContext,
        *,
        spam: SpamAssessmentResult,
        ai_action: Optional[ActionAssessmentResult] = None,
        ai_model: Optional[str] = None,
    ) -> ActionClassificationOutput:
        last_dir = determine_last_message_direction(ctx)

        if ai_action is not None:
            return self._finalize_ai_action(
                ai_action=ai_action,
                ai_model=ai_model,
                spam=spam,
                last_dir=last_dir,
                default_evidence_id=ctx.messages[-1].id if ctx.messages else None,
            )

        if spam.is_spam and last_dir != "outbound":
            return ActionClassificationOutput(
                action=ActionAssessmentResult(
                    action_owner="none",
                    action_status="no_action",
                    action_summary="Spam / unsolicited outreach; no action required.",
                    action_evidence_message_id=ctx.messages[-1].id if ctx.messages else None,
                    last_message_direction=last_dir,
                    confidence=0.8,
                ),
                assignment_source=AssignmentSource.RULE,
                model_or_rule_version=ACTION_CLASSIFIER_VERSION,
            )

        last_msg = ctx.messages[-1] if ctx.messages else None
        has_question = bool(last_msg and "?" in (last_msg.content or ""))
        if last_dir == "outbound":
            owner = "correspondent" if has_question else "none"
            status = "awaiting_their_reply" if has_question else "completed"
            summary = (
                "Awaiting correspondent's reply."
                if has_question
                else "Owner sent latest message; no open ask."
            )
        elif last_dir == "inbound":
            owner = "owner"
            status = "awaiting_our_reply"
            summary = "Inbound message awaiting owner response."
        else:
            owner = "owner" if has_question else "none"
            status = "awaiting_our_reply" if has_question else "no_action"
            summary = "Pending review." if has_question else None

        return ActionClassificationOutput(
            action=ActionAssessmentResult(
                action_owner=owner,
                action_status=status,
                action_summary=summary,
                action_evidence_message_id=last_msg.id if last_msg else None,
                last_message_direction=last_dir,
                confidence=0.65,
            ),
            assignment_source=AssignmentSource.RULE,
            model_or_rule_version=ACTION_CLASSIFIER_VERSION,
        )

    @staticmethod
    def _finalize_ai_action(
        *,
        ai_action: ActionAssessmentResult,
        ai_model: Optional[str],
        spam: SpamAssessmentResult,
        last_dir: str,
        default_evidence_id: Optional[str],
    ) -> ActionClassificationOutput:
        owner = ai_action.action_owner if ai_action.action_owner in VALID_ACTION_OWNERS else "none"
        status = ai_action.action_status if ai_action.action_status in VALID_ACTION_STATUSES else "no_action"
        if spam.is_spam and last_dir != "outbound":
            owner = "none"
            status = "no_action"
        evidence_msg_id = ai_action.action_evidence_message_id or default_evidence_id
        return ActionClassificationOutput(
            action=ActionAssessmentResult(
                action_owner=owner,
                action_status=status,
                action_summary=ai_action.action_summary,
                action_evidence_message_id=evidence_msg_id,
                action_due_at=ai_action.action_due_at,
                last_message_direction=last_dir,
                confidence=ai_action.confidence,
            ),
            assignment_source=AssignmentSource.AI,
            model_or_rule_version=f"openai:{ai_model}" if ai_model else "openai",
        )

    def classify_notification(
        self,
        ctx: NotificationContext,
        *,
        spam: SpamAssessmentResult,
        ai_action: Optional[ActionAssessmentResult] = None,
        ai_model: Optional[str] = None,
    ) -> ActionClassificationOutput:
        if ai_action is not None:
            return self._finalize_ai_action(
                ai_action=ai_action,
                ai_model=ai_model,
                spam=spam,
                last_dir="inbound",
                default_evidence_id=None,
            )
        if spam.is_spam:
            return ActionClassificationOutput(
                action=ActionAssessmentResult(
                    action_owner="none",
                    action_status="no_action",
                    action_summary="Spam / promotional mention; no action required.",
                    last_message_direction="inbound",
                    confidence=0.8,
                ),
                assignment_source=AssignmentSource.RULE,
                model_or_rule_version=ACTION_CLASSIFIER_VERSION,
            )
        combined_text = f"{ctx.summary or ''}\n{ctx.related_post_content or ''}"
        has_question = "?" in combined_text
        if ctx.notification_type == "mention" or has_question:
            owner = "owner"
            status = "awaiting_our_reply"
            summary = (
                "Question raised in notification/post; consider engaging."
                if has_question
                else "Owner @mentioned in LinkedIn post; review for engagement."
            )
        else:
            owner = "none"
            status = "no_action"
            summary = None
        return ActionClassificationOutput(
            action=ActionAssessmentResult(
                action_owner=owner,
                action_status=status,
                action_summary=summary,
                last_message_direction="inbound",
                confidence=0.65,
            ),
            assignment_source=AssignmentSource.RULE,
            model_or_rule_version=ACTION_CLASSIFIER_VERSION,
        )
