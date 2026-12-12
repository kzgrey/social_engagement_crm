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
            owner = ai_action.action_owner
            status = ai_action.action_status
            if owner not in VALID_ACTION_OWNERS:
                owner = "none"
            if status not in VALID_ACTION_STATUSES:
                status = "no_action"

            # Consistency guard: unsolicited spam with no owner reply requires no action.
            if spam.is_spam and last_dir != "outbound":
                owner = "none"
                status = "no_action"

            evidence_msg_id = ai_action.action_evidence_message_id
            if not evidence_msg_id and ctx.messages:
                evidence_msg_id = ctx.messages[-1].id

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
