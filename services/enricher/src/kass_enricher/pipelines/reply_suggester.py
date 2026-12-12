from __future__ import annotations

from typing import Optional

from kass_contracts import AssignmentSource
from kass_enricher.models import (
    ConversationContext,
    IntentClassificationResult,
    ReplySuggestionResult,
)
from kass_enricher.openai_client import OpenAIConversationAnalysis


REPLY_SUGGESTER_VERSION = "reply-rules-v1"


def _recipient_first_name(ctx: ConversationContext) -> str:
    for participant in ctx.participants:
        name = (participant.display_name or "").strip()
        if name:
            return name.split()[0]
    for msg in reversed(ctx.messages):
        name = (msg.author_display_name or "").strip()
        if name:
            return name.split()[0]
    return "there"


def _has_intent_family(intent_ids: set[str], prefix: str) -> bool:
    return any(iid == prefix or iid.startswith(f"{prefix}.") for iid in intent_ids)


class ReplySuggester:
    """Generates suggested reply drafts without sending outbound messages."""

    def suggest(
        self,
        ctx: ConversationContext,
        classification: IntentClassificationResult,
        *,
        ai_analysis: Optional[OpenAIConversationAnalysis] = None,
    ) -> ReplySuggestionResult:
        if ai_analysis is not None and ai_analysis.reply_draft:
            return ReplySuggestionResult(
                draft_text=ai_analysis.reply_draft,
                rationale=ai_analysis.reply_rationale,
                assignment_source=AssignmentSource.AI,
                model_or_rule_version=f"openai:{ai_analysis.model}",
            )

        first_name = _recipient_first_name(ctx)
        intent_ids = {match.intent_id for match in classification.intents}

        if classification.spam.is_spam:
            return ReplySuggestionResult(
                draft_text=(
                    f"Hi {first_name}, thanks for reaching out, though I'm going to pass on this at the moment. "
                    "Wishing you all the best!"
                ),
                rationale=f"Flagged as spam/unsolicited outreach ({classification.spam.reason or 'rule match'}). Polite opt-out draft.",
                assignment_source=AssignmentSource.RULE,
                model_or_rule_version=REPLY_SUGGESTER_VERSION,
            )

        if _has_intent_family(intent_ids, "speaking_request"):
            draft = (
                f"Hi {first_name}, thanks so much for thinking of me for this event. "
                "Could you share the event dates, location, audience profile, and honorarium/budget details so our team can take a closer look?"
            )
            rationale = "Speaking inquiry detected; asks for scheduling and logistics details."
        elif _has_intent_family(intent_ids, "media_request"):
            draft = (
                f"Hi {first_name}, appreciate you reaching out! Please send over the topic focus, target recording window, and format details and we'll see if we can fit it in."
            )
            rationale = "Media/interview inquiry detected; requests format and timing."
        elif _has_intent_family(intent_ids, "advisory_request"):
            draft = (
                f"Hi {first_name}, thank you for reaching out. Could you share a quick summary of the company, stage, and what kind of advisory commitment you're exploring?"
            )
            rationale = "Advisory request detected; asks for brief context."
        elif _has_intent_family(intent_ids, "post_event_engagement") or _has_intent_family(intent_ids, "testimonial"):
            draft = (
                f"Hi {first_name}, thank you for the kind note—I really appreciate hearing that it resonated! Great connecting here."
            )
            rationale = "Post-event or testimonial note detected; warm acknowledgement."
        elif _has_intent_family(intent_ids, "business_opportunity") or _has_intent_family(intent_ids, "consulting_request"):
            draft = (
                f"Hi {first_name}, thanks for sharing this. If you can send a concise overview of what you have in mind and timeline, I'll review it with my team."
            )
            rationale = "Business/consulting opportunity detected; requests concise summary."
        elif _has_intent_family(intent_ids, "fan_mail"):
            draft = (
                f"Hi {first_name}, thank you so much for the generous message—it genuinely means a lot. Wishing you continued success!"
            )
            rationale = "Appreciation/fan message detected; gracious acknowledgement."
        else:
            draft = (
                f"Hi {first_name}, thanks for reaching out and connecting! How can I be helpful?"
            )
            rationale = "General networking / triage greeting draft."

        return ReplySuggestionResult(
            draft_text=draft,
            rationale=rationale,
            assignment_source=AssignmentSource.RULE,
            model_or_rule_version=REPLY_SUGGESTER_VERSION,
        )
