from __future__ import annotations

import re
from typing import Optional

from kass_canonical import Intent
from kass_contracts import AssignmentSource
from kass_enricher.models import (
    ConversationContext,
    IntentClassificationResult,
    IntentMatch,
    NotificationContext,
    SpamAssessmentResult,
)
from kass_enricher.openai_client import OpenAIConversationAnalysis


RULE_MODEL_VERSION = "intent-rules-v1"

_INTENT_PATTERNS: tuple[tuple[str, tuple[str, ...], float], ...] = (
    (
        "speaking_request",
        (
            r"\bspeak(?:ing|er)?\b",
            r"\bkeynote\b",
            r"\bpanel(?:ist)?\b",
            r"\bfireside\s+chat\b",
            r"\bsummit\b",
            r"\bconference\b",
            r"\bstage\b",
        ),
        0.85,
    ),
    (
        "media_request",
        (
            r"\bpodcast\b",
            r"\binterview\b",
            r"\bepisode\b",
            r"\bjournalist\b",
            r"\bpress\b",
            r"\barticle\b",
            r"\bwebinar\b",
        ),
        0.82,
    ),
    (
        "advisory_request",
        (
            r"\badvis(?:or|ory|e)\b",
            r"\bboard\s+(?:seat|member|role)\b",
            r"\bmentor(?:ing|ship)?\b",
            r"\bstrategic\s+guidance\b",
        ),
        0.82,
    ),
    (
        "testimonial",
        (
            r"\btestimonial\b",
            r"\bendorsement\b",
            r"\bquote\b",
            r"\breview\s+of\s+your\b",
        ),
        0.8,
    ),
    (
        "post_event_engagement",
        (
            r"\bgreat\s+meeting\s+you\b",
            r"\bnice\s+meeting\s+you\b",
            r"\bsaw\s+you\s+speak\b",
            r"\benjoyed\s+your\s+(?:talk|keynote|session|presentation)\b",
            r"\bafter\s+the\s+(?:event|conference|summit|talk)\b",
        ),
        0.84,
    ),
    (
        "business_opportunity",
        (
            r"\bpartner(?:ship)?\b",
            r"\binvest(?:ment|or|ing)?\b",
            r"\bsponsor(?:ship)?\b",
            r"\bconsulting\b",
            r"\bcollaborat(?:e|ion)\b",
            r"\bproposal\b",
            r"\bequity\b",
        ),
        0.78,
    ),
    (
        "fan_mail",
        (
            r"\b(?:big|huge)\s+fan\b",
            r"\blove\s+your\s+(?:work|book|talks?|content)\b",
            r"\binspired\s+by\b",
            r"\bthank\s+you\s+(?:so\s+much|for\s+sharing)\b",
            r"\breally\s+appreciated?\b",
        ),
        0.76,
    ),
    (
        "general_networking",
        (
            r"\bcatch\s+up\b",
            r"\bstay\s+in\s+touch\b",
            r"\bgrab\s+(?:a\s+)?coffee\b",
            r"\bconnect(?:ing)?\b",
            r"\bintroduc(?:e|tion)\b",
        ),
        0.7,
    ),
)

_NOTIFICATION_INTENT_PATTERNS: tuple[tuple[str, tuple[str, ...], float], ...] = (
    (
        "social_engagement.comment_mention",
        (r"\bmentioned you in a comment\b", r"\btagged you in a comment\b"),
        0.86,
    ),
    (
        "social_engagement.content_share",
        (r"\breposted\b", r"\bshared your (?:post|article|book|video)\b", r"\brecommended reading\b"),
        0.82,
    ),
    (
        "social_engagement.post_mention",
        (r"\bmentioned you in a post\b", r"\btagged you in a post\b"),
        0.78,
    ),
)

_SPAM_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\bguarantee(?:d)?\s+(?:roi|leads|appointments|meetings)\b", "Promised lead/ROI outreach template"),
    (r"\bbook\s+a\s+(?:quick\s+)?\d{1,2}[\s-]?min(?:ute)?\s+call\b", "Cold calendar pitch"),
    (r"\b(?:quick|short)\s+question\b", "Generic cold outreach opener"),
    (r"\b(?:lead\s+generation|cold\s+outreach|seo\s+services|link\s+building)\b", "Unsolicited agency/growth pitch"),
    (r"\b(?:offshore|outsourc(?:e|ing)|dedicated)\s+developers?\b", "Unsolicited staffing pitch"),
    (r"\b(?:crypto|token\s+launch|airdrop|forex|guaranteed\s+returns)\b", "Promotional/crypto solicitation"),
    (r"\bare\s+you\s+the\s+right\s+person\b", "Automated SDR routing probe"),
    (r"\bspecial\s+offer\b|\bunsubscribe\b|\blimited[\s-]time\b", "Bulk marketing language"),
)


class IntentClassifier:
    """Classifies conversation and notification intents and evaluates spam as an orthogonal meta-assessment."""

    def _classify_rules(
        self,
        text: str,
        enabled_intents: list[Intent],
        *,
        extra_patterns: tuple[tuple[str, tuple[str, ...], float], ...] = (),
        fallback_label: str = "conversation",
    ) -> IntentClassificationResult:
        enabled_ids = {intent.id for intent in enabled_intents}
        lowered = text.lower()

        matched: list[IntentMatch] = []
        seen_ids: set[str] = set()
        for intent_id, patterns, base_conf in (*_INTENT_PATTERNS, *extra_patterns):
            if intent_id not in enabled_ids or intent_id in seen_ids:
                continue
            hits: list[str] = []
            for pattern in patterns:
                m = re.search(pattern, lowered)
                if m:
                    hits.append(m.group(0))
            if hits:
                seen_ids.add(intent_id)
                conf = min(0.95, base_conf + 0.03 * (len(hits) - 1))
                matched.append(
                    IntentMatch(
                        intent_id=intent_id,
                        confidence=round(conf, 4),
                        evidence=f"Matched phrase(s): {', '.join(hits[:3])}",
                    )
                )

        if not matched:
            fallback_id = (
                "other_review.unclassified"
                if "other_review.unclassified" in enabled_ids
                else ("other_review" if "other_review" in enabled_ids else None)
            )
            if fallback_id is not None:
                preview = " ".join(text.split())[:180].strip()
                matched.append(
                    IntentMatch(
                        intent_id=fallback_id,
                        confidence=0.5,
                        evidence="No specific topical rule matched; queued for review.",
                        llm_description=(
                            f"Rule fallback could not classify {fallback_label} ({preview})"
                            if preview
                            else f"Rule fallback could not classify empty {fallback_label}; queued for review."
                        ),
                    )
                )

        spam_reasons: list[str] = []
        for pattern, label in _SPAM_PATTERNS:
            if re.search(pattern, lowered):
                spam_reasons.append(label)

        is_spam = len(spam_reasons) > 0
        spam_conf = (
            min(0.95, 0.72 + 0.08 * (len(spam_reasons) - 1))
            if is_spam
            else 0.85
        )
        spam_result = SpamAssessmentResult(
            is_spam=is_spam,
            confidence=round(spam_conf, 4),
            reason="; ".join(spam_reasons[:3])
            if spam_reasons
            else "No unsolicited outreach patterns detected.",
        )

        return IntentClassificationResult(
            intents=matched,
            spam=spam_result,
            assignment_source=AssignmentSource.RULE,
            model_or_rule_version=RULE_MODEL_VERSION,
        )

    def classify(
        self,
        ctx: ConversationContext,
        enabled_intents: list[Intent],
        *,
        ai_analysis: Optional[OpenAIConversationAnalysis] = None,
    ) -> IntentClassificationResult:
        if ai_analysis is not None:
            return IntentClassificationResult(
                intents=ai_analysis.intents,
                spam=ai_analysis.spam,
                assignment_source=AssignmentSource.AI,
                model_or_rule_version=f"openai:{ai_analysis.model}",
            )
        return self._classify_rules(
            ctx.format_transcript(),
            enabled_intents,
            fallback_label="conversation",
        )

    def classify_notification(
        self,
        ctx: NotificationContext,
        enabled_intents: list[Intent],
        *,
        ai_analysis: Optional[OpenAIConversationAnalysis] = None,
    ) -> IntentClassificationResult:
        if ai_analysis is not None:
            return IntentClassificationResult(
                intents=ai_analysis.intents,
                spam=ai_analysis.spam,
                assignment_source=AssignmentSource.AI,
                model_or_rule_version=f"openai:{ai_analysis.model}",
            )
        return self._classify_rules(
            ctx.format_context(),
            enabled_intents,
            extra_patterns=_NOTIFICATION_INTENT_PATTERNS,
            fallback_label="notification",
        )
